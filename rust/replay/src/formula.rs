//! Scalar feature formula expressions with Studio's null and boolean semantics.

use std::cmp::Ordering;

use crate::{Result, invalid};

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Scalar<'a> {
    Null,
    Bool(bool),
    Number(f64),
    Text(&'a str),
}

impl Scalar<'_> {
    pub(crate) fn truth(self) -> bool {
        match self {
            Self::Null => false,
            Self::Bool(value) => value,
            Self::Number(value) => value != 0.0,
            Self::Text(value) => !value.is_empty(),
        }
    }

    fn number(self) -> Option<f64> {
        match self {
            Self::Number(value) => Some(value),
            Self::Bool(value) => Some(if value { 1.0 } else { 0.0 }),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug)]
enum Compare {
    Equal,
    Unequal,
    Less,
    LessEqual,
    Greater,
    GreaterEqual,
}

impl Compare {
    fn apply(self, left: Scalar<'_>, right: Scalar<'_>, explicit_null: bool) -> Result<bool> {
        if left == Scalar::Null || right == Scalar::Null {
            return Ok(explicit_null && match self {
                Self::Equal => left == right,
                Self::Unequal => left != right,
                _ => false,
            });
        }
        let ordering = match (left, right) {
            (Scalar::Text(left), Scalar::Text(right)) => Some(left.cmp(right)),
            (left, right) => left.number().zip(right.number())
                .and_then(|(left, right)| left.partial_cmp(&right)),
        };
        match self {
            Self::Equal => Ok(ordering == Some(Ordering::Equal)),
            Self::Unequal => Ok(ordering != Some(Ordering::Equal)),
            _ if ordering.is_none() => Err(invalid("incomparable historical formula operands")),
            Self::Less => Ok(ordering == Some(Ordering::Less)),
            Self::LessEqual => Ok(ordering != Some(Ordering::Greater)),
            Self::Greater => Ok(ordering == Some(Ordering::Greater)),
            Self::GreaterEqual => Ok(ordering != Some(Ordering::Less)),
        }
    }
}

#[derive(Clone, Copy, Debug)]
enum Arithmetic { Add, Subtract, Multiply, Divide }

#[derive(Clone, Copy, Debug)]
enum ScalarFunction { Min, Max, CountTrue, Abs, Floor, Ceil, Clamp }

impl ScalarFunction {
    fn parse(name: &str) -> Option<Self> {
        match name {
            "min" => Some(Self::Min),
            "max" => Some(Self::Max),
            "count_true" => Some(Self::CountTrue),
            "abs" => Some(Self::Abs),
            "floor" => Some(Self::Floor),
            "ceil" => Some(Self::Ceil),
            "clamp" => Some(Self::Clamp),
            _ => None,
        }
    }

    fn validate(self, count: usize) -> Result<()> {
        let valid = match self {
            Self::Min | Self::Max | Self::CountTrue => count >= 1,
            Self::Abs | Self::Floor | Self::Ceil => count == 1,
            Self::Clamp => count == 3,
        };
        if !valid {
            return Err(invalid("invalid historical formula function arguments"));
        }
        Ok(())
    }

    fn evaluate<'a>(self, arguments: &[Scalar<'a>]) -> Result<Scalar<'a>> {
        if arguments.contains(&Scalar::Null) {
            return Ok(Scalar::Null);
        }
        if matches!(self, Self::CountTrue) {
            return Ok(Scalar::Number(arguments.iter().filter(|argument| argument.truth()).count() as f64));
        }
        let numbers = arguments.iter().map(|argument| {
            argument.number().ok_or_else(|| invalid("historical formula function requires numeric inputs"))
        }).collect::<Result<Vec<_>>>()?;
        let first = numbers[0];
        Ok(Scalar::Number(match self {
            Self::Min => numbers.into_iter().fold(f64::INFINITY, f64::min),
            Self::Max => numbers.into_iter().fold(f64::NEG_INFINITY, f64::max),
            Self::Abs => first.abs(),
            Self::Floor if first.is_finite() => first.floor(),
            Self::Ceil if first.is_finite() => first.ceil(),
            Self::Floor | Self::Ceil => return Ok(Scalar::Null),
            Self::Clamp => first.max(numbers[1]).min(numbers[2]),
            Self::CountTrue => unreachable!("handled before numeric conversion"),
        }))
    }
}

#[derive(Debug)]
enum Expression {
    Null,
    Boolean(bool),
    Number(f64),
    String(String),
    Input(usize),
    Call(ScalarFunction, Vec<Self>),
    Not(Box<Self>),
    Minus(Box<Self>),
    BooleanPair { left: Box<Self>, right: Box<Self>, conjunction: bool },
    Arithmetic { left: Box<Self>, right: Box<Self>, operator: Arithmetic },
    Comparison { left: Box<Self>, tail: Vec<(Compare, Self)> },
}

impl Expression {
    fn supports_bounded_transform(&self) -> bool {
        match self {
            Self::Call(function, args) => {
                matches!(function, ScalarFunction::Min | ScalarFunction::Max | ScalarFunction::CountTrue | ScalarFunction::Abs)
                    && args.iter().all(Self::supports_bounded_transform)
            }
            Self::Not(operand) | Self::Minus(operand) => operand.supports_bounded_transform(),
            Self::BooleanPair { left, right, .. } | Self::Arithmetic { left, right, .. } => {
                left.supports_bounded_transform() && right.supports_bounded_transform()
            }
            Self::Comparison { left, tail } => {
                left.supports_bounded_transform()
                    && tail.iter().all(|(_, right)| right.supports_bounded_transform())
            }
            _ => true,
        }
    }

    fn evaluate<'a>(&'a self, inputs: &[Scalar<'a>]) -> Result<Scalar<'a>> {
        Ok(match self {
            Self::Null => Scalar::Null,
            Self::Boolean(value) => Scalar::Bool(*value),
            Self::Number(value) => Scalar::Number(*value),
            Self::String(value) => Scalar::Text(value),
            Self::Input(index) => inputs[*index],
            Self::Call(function, arguments) => {
                let values = arguments.iter().map(|arg| arg.evaluate(inputs))
                    .collect::<Result<Vec<_>>>()?;
                function.evaluate(&values)?
            }
            Self::Not(operand) => Scalar::Bool(!operand.evaluate(inputs)?.truth()),
            Self::Minus(operand) => operand.evaluate(inputs)?.number()
                .map_or(Scalar::Null, |value| Scalar::Number(-value)),
            Self::BooleanPair { left, right, conjunction } => {
                let left = left.evaluate(inputs)?.truth();
                let right = right.evaluate(inputs)?.truth();
                Scalar::Bool(if *conjunction { left && right } else { left || right })
            }
            Self::Arithmetic { left, right, operator } => {
                let left = left.evaluate(inputs)?;
                let right = right.evaluate(inputs)?;
                let Some((left, right)) = left.number().zip(right.number()) else {
                    return Ok(Scalar::Null);
                };
                Scalar::Number(match operator {
                    Arithmetic::Add => left + right,
                    Arithmetic::Subtract => left - right,
                    Arithmetic::Multiply => left * right,
                    Arithmetic::Divide if right != 0.0 => left / right,
                    Arithmetic::Divide => return Ok(Scalar::Null),
                })
            }
            Self::Comparison { left, tail } => {
                let mut value = left.evaluate(inputs)?;
                for (operator, right) in tail {
                    let next = right.evaluate(inputs)?;
                    let presence_test = tail.len() == 1
                        && (matches!(left.as_ref(), Self::Null) || matches!(right, Self::Null));
                    if !operator.apply(value, next, presence_test)? {
                        return Ok(Scalar::Bool(false));
                    }
                    value = next;
                }
                Scalar::Bool(true)
            }
        })
    }
}

#[derive(Debug)]
pub(crate) struct ScalarFormula {
    expression: Expression,
    inputs: usize,
}

impl ScalarFormula {
    pub(crate) fn compile(expression: &str, inputs: &[&str]) -> Result<Self> {
        if expression.len() > 4096 {
            return Err(invalid("historical formula exceeds scalar plan limit"));
        }
        let mut parser = Parser { tokens: tokenize(expression)?.into_iter().peekable(), inputs };
        let expression = parser.expression(0, 0)?;
        if parser.tokens.peek().is_some() {
            return Err(invalid("unexpected syntax after historical formula"));
        }
        Ok(Self { expression, inputs: inputs.len() })
    }

    pub(crate) fn supports_bounded_transform(&self) -> bool {
        self.expression.supports_bounded_transform()
    }

    pub(crate) fn returns_boolean(&self, boolean_inputs: &[usize]) -> bool {
        match &self.expression {
            Expression::Boolean(_) | Expression::Not(_) | Expression::BooleanPair { .. }
            | Expression::Comparison { .. } => true,
            Expression::Input(index) => boolean_inputs.contains(index),
            _ => false,
        }
    }

    pub(crate) fn evaluate<'a>(&'a self, values: &[Scalar<'a>]) -> Result<Scalar<'a>> {
        if values.len() != self.inputs {
            return Err(invalid("missing historical formula input slots"));
        }
        self.expression.evaluate(values)
    }
}

#[derive(Clone, Debug)]
enum Token<'a> {
    Identifier(&'a str),
    Text(&'a str),
    Number(f64),
    Arithmetic(Arithmetic),
    Compare(Compare),
    Left,
    Right,
    Comma,
}

fn tokenize(mut source: &str) -> Result<Vec<Token<'_>>> {
    let mut tokens = Vec::new();
    while !source.trim_start().is_empty() {
        source = source.trim_start();
        let current = source.as_bytes()[0];
        let token = match current {
            b'\'' | b'"' => {
                let end = source[1..].find(char::from(current))
                    .ok_or_else(|| invalid("unterminated historical formula string"))? + 1;
                let text = &source[1..end];
                if text.contains('\\') {
                    return Err(invalid("escaped historical formula strings need a literal adapter"));
                }
                source = &source[end + 1..];
                Token::Text(text)
            }
            b'0'..=b'9' => {
                let length = source.bytes().take_while(|byte| byte.is_ascii_digit() || *byte == b'.').count();
                let parsed = source[..length].parse::<f64>()?;
                if !parsed.is_finite() {
                    return Err(invalid("nonfinite historical formula literal"));
                }
                source = &source[length..];
                Token::Number(parsed)
            }
            b'a'..=b'z' | b'A'..=b'Z' | b'_' => {
                let length = source.bytes().take_while(|byte| {
                    byte.is_ascii_alphanumeric() || matches!(*byte, b'_' | b'.')
                }).count();
                let name = &source[..length];
                source = &source[length..];
                Token::Identifier(name)
            }
            b'+' | b'-' | b'*' | b'/' | b'(' | b')' | b',' => {
                source = &source[1..];
                match current {
                    b'+' => Token::Arithmetic(Arithmetic::Add),
                    b'-' => Token::Arithmetic(Arithmetic::Subtract),
                    b'*' => Token::Arithmetic(Arithmetic::Multiply),
                    b'/' => Token::Arithmetic(Arithmetic::Divide),
                    b'(' => Token::Left,
                    b')' => Token::Right,
                    _ => Token::Comma,
                }
            }
            _ => {
                let (operator, length) = [
                    ("==", Compare::Equal), ("!=", Compare::Unequal), ("<=", Compare::LessEqual),
                    (">=", Compare::GreaterEqual), ("<", Compare::Less), (">", Compare::Greater),
                ].into_iter().find_map(|(symbol, operator)| {
                    source.starts_with(symbol).then_some((operator, symbol.len()))
                }).ok_or_else(|| invalid("unsupported historical scalar formula token"))?;
                source = &source[length..];
                Token::Compare(operator)
            }
        };
        tokens.push(token);
        if tokens.len() > 256 {
            return Err(invalid("historical formula exceeds scalar token limit"));
        }
    }
    Ok(tokens)
}

struct Parser<'a, 'b> {
    tokens: std::iter::Peekable<std::vec::IntoIter<Token<'a>>>,
    inputs: &'b [&'b str],
}

impl Parser<'_, '_> {
    fn call(&mut self, name: &str, depth: usize) -> Result<Expression> {
        let function = ScalarFunction::parse(name)
            .ok_or_else(|| invalid(format!("historical scalar formula function unsupported: {name}")))?;
        self.tokens.next();
        let mut arguments = Vec::new();
        loop {
            arguments.push(self.expression(0, depth + 1)?);
            match self.tokens.next() {
                Some(Token::Right) => break,
                Some(Token::Comma) => (),
                _ => return Err(invalid("historical formula function missing closing parenthesis")),
            }
        }
        function.validate(arguments.len())?;
        Ok(Expression::Call(function, arguments))
    }

    fn expression(&mut self, precedence: u8, depth: usize) -> Result<Expression> {
        if depth > 32 {
            return Err(invalid("historical formula exceeds scalar nesting limit"));
        }
        let mut left = match self.tokens.next() {
            Some(Token::Identifier("not")) => Expression::Not(Box::new(self.expression(3, depth + 1)?)),
            Some(Token::Identifier("None" | "null")) => Expression::Null,
            Some(Token::Identifier("True")) => Expression::Boolean(true),
            Some(Token::Identifier("False")) => Expression::Boolean(false),
            Some(Token::Identifier(name)) if matches!(self.tokens.peek(), Some(Token::Left)) => {
                self.call(name, depth)?
            }
            Some(Token::Identifier(name)) => {
                let index = self.inputs.iter().position(|&slot| slot == name)
                    .ok_or_else(|| invalid(format!("unknown historical formula input {name}")))?;
                Expression::Input(index)
            }
            Some(Token::Number(value)) => Expression::Number(value),
            Some(Token::Text(value)) => Expression::String(value.to_owned()),
            Some(Token::Arithmetic(Arithmetic::Add)) => self.expression(7, depth + 1)?,
            Some(Token::Arithmetic(Arithmetic::Subtract)) =>
                Expression::Minus(Box::new(self.expression(7, depth + 1)?)),
            Some(Token::Left) => {
                let expression = self.expression(0, depth + 1)?;
                if !matches!(self.tokens.next(), Some(Token::Right)) {
                    return Err(invalid("missing closing parenthesis in historical formula"));
                }
                expression
            }
            _ => return Err(invalid("missing historical formula operand")),
        };
        loop {
            let rank = match self.tokens.peek() {
                Some(Token::Identifier("or")) => 1,
                Some(Token::Identifier("and")) => 2,
                Some(Token::Compare(_)) => 4,
                Some(Token::Arithmetic(Arithmetic::Add | Arithmetic::Subtract)) => 5,
                Some(Token::Arithmetic(Arithmetic::Multiply | Arithmetic::Divide)) => 6,
                _ => break,
            };
            if rank < precedence {
                break;
            }
            let operator = self.tokens.next().expect("selected operator");
            left = match operator {
                Token::Compare(operator) => {
                    let mut tail = vec![(operator, self.expression(rank + 1, depth + 1)?)];
                    while let Some(Token::Compare(operator)) = self.tokens.peek() {
                        let operator = *operator;
                        self.tokens.next();
                        tail.push((operator, self.expression(rank + 1, depth + 1)?));
                    }
                    Expression::Comparison { left: Box::new(left), tail }
                }
                Token::Arithmetic(operator) => Expression::Arithmetic {
                    left: Box::new(left), right: Box::new(self.expression(rank + 1, depth + 1)?), operator,
                },
                Token::Identifier(name) => Expression::BooleanPair {
                    left: Box::new(left), right: Box::new(self.expression(rank + 1, depth + 1)?),
                    conjunction: name == "and",
                },
                _ => unreachable!("selected formula operator"),
            };
        }
        Ok(left)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn evaluates_market_clock_and_chained_comparisons() {
        let formula = ScalarFormula::compile(
            "not input.missing and 40 < input.rsi <= 60 and input.clock >= '09:35:00'",
            &["input.missing", "input.rsi", "input.clock"],
        ).unwrap();
        assert_eq!(formula.evaluate(&[Scalar::Null, Scalar::Number(50.0), Scalar::Text("09:35:00")]).unwrap(), Scalar::Bool(true));
        assert_eq!(formula.evaluate(&[Scalar::Null, Scalar::Null, Scalar::Text("09:35:00")]).unwrap(), Scalar::Bool(false));
    }

    #[test]
    fn scalar_functions_preserve_nulls_and_nested_arguments() {
        let formula = ScalarFormula::compile(
            "count_true(clamp(input.rsi, 0, 100) > 50, abs(input.pnl) <= 2) >= 2",
            &["input.rsi", "input.pnl"],
        ).unwrap();
        assert_eq!(formula.evaluate(&[Scalar::Number(70.0), Scalar::Number(-2.0)]).unwrap(), Scalar::Bool(true));
        assert_eq!(formula.evaluate(&[Scalar::Null, Scalar::Number(-2.0)]).unwrap(), Scalar::Bool(false));
        assert!(ScalarFormula::compile("clamp(input.rsi, 0)", &["input.rsi"]).is_err());
    }

    #[test]
    fn preserves_explicit_presence_checks_and_division_by_zero() {
        let formula = ScalarFormula::compile("input.left != null and input.left / input.right > 1", &["input.left", "input.right"]).unwrap();
        assert_eq!(formula.evaluate(&[Scalar::Number(4.0), Scalar::Number(2.0)]).unwrap(), Scalar::Bool(true));
        assert_eq!(formula.evaluate(&[Scalar::Number(4.0), Scalar::Number(0.0)]).unwrap(), Scalar::Bool(false));
        assert_eq!(formula.evaluate(&[Scalar::Null, Scalar::Number(2.0)]).unwrap(), Scalar::Bool(false));
    }
}
