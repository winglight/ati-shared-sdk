//! Scalar feature formula expressions with Studio's null and boolean semantics.

use std::{cmp::Ordering, collections::BTreeMap};

use crate::{Result, invalid};

const MAX_FORMULA_BARS: usize = 10_000;

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Scalar<'a> {
    Null,
    Bool(bool),
    Number(f64),
    Text(&'a str),
    TextList(&'a [String]),
    TextMap(&'a BTreeMap<String, String>),
}

impl Scalar<'_> {
    pub(crate) fn truth(self) -> bool {
        match self {
            Self::Null => false,
            Self::Bool(value) => value,
            Self::Number(value) => value != 0.0,
            Self::Text(value) => !value.is_empty(),
            Self::TextList(value) => !value.is_empty(),
            Self::TextMap(value) => !value.is_empty(),
        }
    }

    fn number(self) -> Option<f64> {
        match self {
            Self::Number(value) => Some(value),
            Self::Bool(value) => Some(if value { 1.0 } else { 0.0 }),
            _ => None,
        }
    }

    fn numeric_expression(self) -> Option<f64> {
        if let Self::Text(value) = self {
            let value = value.trim();
            // Market-clock values are commonly compared as text.
            if value.contains(':') || value.as_bytes().get(4) == Some(&b'-') && value.as_bytes().get(7) == Some(&b'-') {
                return None;
            }
            value.parse::<f64>().ok().filter(|number| number.is_finite())
        } else {
            self.number()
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
    In,
    NotIn,
}

impl Compare {
    fn apply(self, left: Scalar<'_>, right: Scalar<'_>, explicit_null: bool) -> Result<bool> {
        if matches!(self, Self::In | Self::NotIn) {
            let present = match (left, right) {
                (Scalar::Text(item), Scalar::TextList(items)) => items.iter().any(|value| value == item),
                (Scalar::Text(item), Scalar::TextMap(items)) => items.contains_key(item),
                (Scalar::Text(item), Scalar::Text(text)) => text.contains(item),
                (Scalar::Null, _) | (_, Scalar::Null) => return Ok(false),
                (_, Scalar::TextList(_)) => false,
                _ => return Err(invalid("historical formula membership requires text or a text list")),
            };
            return Ok(present == matches!(self, Self::In));
        }
        if left == Scalar::Null || right == Scalar::Null {
            return Ok(explicit_null && match self {
                Self::Equal => left == right,
                Self::Unequal => left != right,
                _ => false,
            });
        }
        let ordering = match (left, right) {
            (Scalar::Text(a), Scalar::Text(b)) => left.numeric_expression().zip(right.numeric_expression())
                .map_or_else(|| Some(a.cmp(b)), |(a, b)| a.partial_cmp(&b)),
            (Scalar::Text(_), Scalar::Number(_)) | (Scalar::Number(_), Scalar::Text(_)) =>
                left.numeric_expression().zip(right.numeric_expression())
                    .and_then(|(left, right)| left.partial_cmp(&right)),
            (Scalar::TextList(left), Scalar::TextList(right)) => Some(left.cmp(right)),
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
            Self::In | Self::NotIn => unreachable!("membership already evaluated"),
        }
    }
}

#[derive(Clone, Copy, Debug)]
enum Arithmetic { Add, Subtract, Multiply, Divide, Power }

#[derive(Clone, Copy, Debug)]
enum ScalarFunction { Min, Max, CountTrue, Abs, Floor, Ceil, Round, Clamp }

impl ScalarFunction {
    fn parse(name: &str) -> Option<Self> {
        match name {
            "min" => Some(Self::Min),
            "max" => Some(Self::Max),
            "count_true" => Some(Self::CountTrue),
            "abs" => Some(Self::Abs),
            "floor" => Some(Self::Floor),
            "ceil" => Some(Self::Ceil),
            "round" => Some(Self::Round),
            "clamp" => Some(Self::Clamp),
            _ => None,
        }
    }

    fn validate(self, count: usize) -> Result<()> {
        let valid = match self {
            Self::Min | Self::Max | Self::CountTrue => count >= 1,
            Self::Abs | Self::Floor | Self::Ceil | Self::Round => count == 1,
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
            argument.numeric_expression().ok_or_else(|| invalid("historical formula function requires numeric inputs"))
        }).collect::<Result<Vec<_>>>()?;
        let first = numbers[0];
        Ok(Scalar::Number(match self {
            Self::Min => numbers.into_iter().fold(f64::INFINITY, f64::min),
            Self::Max => numbers.into_iter().fold(f64::NEG_INFINITY, f64::max),
            Self::Abs => first.abs(),
            Self::Floor if first.is_finite() => first.floor(),
            Self::Ceil if first.is_finite() => first.ceil(),
            Self::Round if first.is_finite() => first.round_ties_even(),
            Self::Floor | Self::Ceil | Self::Round => return Ok(Scalar::Null),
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
    Lag(Box<Self>, usize),
    Lookup { map: Box<Self>, key: Box<Self> },
    Window { function: WindowFunction, input: usize, length: usize },
    Not(Box<Self>),
    Minus(Box<Self>),
    BooleanPair { left: Box<Self>, right: Box<Self>, conjunction: bool },
    Arithmetic { left: Box<Self>, right: Box<Self>, operator: Arithmetic },
    Comparison { left: Box<Self>, tail: Vec<(Compare, Self)> },
    Conditional { when: Box<Self>, yes: Box<Self>, no: Box<Self> },
}

#[derive(Debug)]
enum WindowFunction {
    Highest,
    Lowest,
    Sum,
    Mean,
    Std,
    Wma,
}

impl WindowFunction {
    fn parse(name: &str) -> Option<Self> {
        Some(match name {
            "highest" => Self::Highest,
            "lowest" => Self::Lowest,
            "rolling_sum" => Self::Sum,
            "rolling_mean" => Self::Mean,
            "rolling_std" => Self::Std,
            "rolling_wma" => Self::Wma,
            _ => return None,
        })
    }

    fn evaluate<'a>(
        &self, lookup: &impl Fn(usize, usize) -> Scalar<'a>, input: usize, age: usize, length: usize,
    ) -> Scalar<'a> {
        let values = || (age..age + length).rev().filter_map(|row| match lookup(input, row) {
            Scalar::Number(number) => Some(number),
            _ => None,
        });
        let value = match self {
            Self::Highest => values().reduce(f64::max),
            Self::Lowest => values().reduce(f64::min),
            _ => {
                let mut sum = 0.0;
                let mut count = 0;
                for value in values() {
                    count += 1;
                    sum += if matches!(self, Self::Wma) { value * count as f64 } else { value };
                }
                if count != length {
                    return Scalar::Null;
                }
                let length = length as f64;
                let mean = sum / length;
                Some(match self {
                    Self::Sum => sum,
                    Self::Mean => mean,
                    Self::Std => (values().map(|value| {
                        let deviation = value - mean;
                        deviation * deviation
                    }).sum::<f64>() / length).sqrt(),
                    Self::Wma => sum / (length * (length + 1.0) / 2.0),
                    _ => unreachable!("extrema are handled separately"),
                })
            }
        };
        value.map_or(Scalar::Null, Scalar::Number)
    }
}

impl Expression {
    fn supports_bounded_transform(&self, state_machine_window: bool) -> bool {
        match self {
            Self::Call(function, args) => {
                (matches!(function, ScalarFunction::Min | ScalarFunction::Max | ScalarFunction::CountTrue | ScalarFunction::Abs)
                    || state_machine_window && matches!(function, ScalarFunction::Round))
                    && args.iter().all(|arg| arg.supports_bounded_transform(state_machine_window))
            }
            Self::Not(operand) | Self::Minus(operand) => operand.supports_bounded_transform(state_machine_window),
            Self::BooleanPair { left, right, .. } | Self::Arithmetic { left, right, .. }
            | Self::Lookup { map: left, key: right } => {
                left.supports_bounded_transform(state_machine_window) && right.supports_bounded_transform(state_machine_window)
            }
            Self::Comparison { left, tail } => {
                left.supports_bounded_transform(state_machine_window)
                    && tail.iter().all(|(_, right)| right.supports_bounded_transform(state_machine_window))
            }
            Self::Conditional { when, yes, no } => {
                [when, yes, no].into_iter().all(|expr| expr.supports_bounded_transform(state_machine_window))
            }
            Self::Lag(value, _) => state_machine_window && value.supports_bounded_transform(true),
            Self::Window { .. } => false,
            _ => true,
        }
    }

    fn lookback(&self) -> usize {
        match self {
            Self::Lag(expression, age) => expression.lookback() + age,
            Self::Window { length, .. } => length - 1,
            Self::Call(_, arguments) => arguments.iter().map(Self::lookback).max().unwrap_or(0),
            Self::Not(value) | Self::Minus(value) => value.lookback(),
            Self::BooleanPair { left, right, .. } | Self::Arithmetic { left, right, .. }
            | Self::Lookup { map: left, key: right } => {
                left.lookback().max(right.lookback())
            }
            Self::Comparison { left, tail } => tail.iter().fold(left.lookback(), |limit, (_, right)| {
                limit.max(right.lookback())
            }),
            Self::Conditional { when, yes, no } => when.lookback().max(yes.lookback()).max(no.lookback()),
            _ => 0,
        }
    }

    fn collect_inputs(&self, slots: &mut Vec<usize>, current_only: bool) {
        match self {
            Self::Input(slot) | Self::Window { input: slot, .. } => slots.push(*slot),
            Self::Lag(_, age) if current_only && *age > 0 => (),
            Self::Lag(value, _) | Self::Not(value) | Self::Minus(value) => value.collect_inputs(slots, current_only),
            Self::Call(_, arguments) => {
                for argument in arguments {
                    argument.collect_inputs(slots, current_only);
                }
            }
            Self::BooleanPair { left, right, .. } | Self::Arithmetic { left, right, .. }
            | Self::Lookup { map: left, key: right } => {
                left.collect_inputs(slots, current_only);
                right.collect_inputs(slots, current_only);
            }
            Self::Comparison { left, tail } => {
                left.collect_inputs(slots, current_only);
                for (_, right) in tail {
                    right.collect_inputs(slots, current_only);
                }
            }
            Self::Conditional { when, yes, no } => {
                when.collect_inputs(slots, current_only);
                yes.collect_inputs(slots, current_only);
                no.collect_inputs(slots, current_only);
            }
            _ => (),
        }
    }

    fn evaluate<'a>(&'a self, lookup: &impl Fn(usize, usize) -> Scalar<'a>, age: usize) -> Result<Scalar<'a>> {
        Ok(match self {
            Self::Null => Scalar::Null,
            Self::Boolean(value) => Scalar::Bool(*value),
            Self::Number(value) => Scalar::Number(*value),
            Self::String(value) => Scalar::Text(value),
            Self::Input(index) => lookup(*index, age),
            Self::Call(function, arguments) => {
                let values = arguments.iter().map(|arg| arg.evaluate(lookup, age))
                    .collect::<Result<Vec<_>>>()?;
                function.evaluate(&values)?
            }
            Self::Lag(expression, offset) => expression.evaluate(lookup, age + offset)?,
            Self::Lookup { map, key } => match (map.evaluate(lookup, age)?, key.evaluate(lookup, age)?) {
                (Scalar::TextMap(values), Scalar::Text(key)) => values.get(key).map_or(Scalar::Null, |value| Scalar::Text(value)),
                (Scalar::Null, _) | (_, Scalar::Null) => Scalar::Null,
                _ => return Err(invalid("historical formula lookup requires a named map key")),
            },
            Self::Window { function, input, length } => function.evaluate(lookup, *input, age, *length),
            Self::Not(operand) => Scalar::Bool(!operand.evaluate(lookup, age)?.truth()),
            Self::Minus(operand) => operand.evaluate(lookup, age)?.numeric_expression()
                .map_or(Scalar::Null, |value| Scalar::Number(-value)),
            Self::BooleanPair { left, right, conjunction } => {
                let left = left.evaluate(lookup, age)?.truth();
                Scalar::Bool(if *conjunction == left { right.evaluate(lookup, age)?.truth() } else { left })
            }
            Self::Arithmetic { left, right, operator } => {
                let left = left.evaluate(lookup, age)?;
                let right = right.evaluate(lookup, age)?;
                let has_text = matches!(left, Scalar::Text(_)) || matches!(right, Scalar::Text(_));
                let has_bool = matches!(left, Scalar::Bool(_)) || matches!(right, Scalar::Bool(_));
                let numeric = if has_text && has_bool { None } else {
                    left.numeric_expression().zip(right.numeric_expression())
                };
                let Some((left, right)) = numeric else {
                    return Ok(Scalar::Null);
                };
                Scalar::Number(match operator {
                    Arithmetic::Add => left + right,
                    Arithmetic::Subtract => left - right,
                    Arithmetic::Multiply => left * right,
                    Arithmetic::Divide if right != 0.0 => left / right,
                    Arithmetic::Divide => return Ok(Scalar::Null),
                    Arithmetic::Power => {
                        let value = left.powf(right);
                        if !value.is_finite() { return Ok(Scalar::Null); }
                        value
                    }
                })
            }
            Self::Comparison { left, tail } => {
                let mut value = left.evaluate(lookup, age)?;
                for (operator, right) in tail {
                    let next = right.evaluate(lookup, age)?;
                    let presence_test = tail.len() == 1
                        && (matches!(left.as_ref(), Self::Null) || matches!(right, Self::Null));
                    if !operator.apply(value, next, presence_test)? {
                        return Ok(Scalar::Bool(false));
                    }
                    value = next;
                }
                Scalar::Bool(true)
            }
            Self::Conditional { when, yes, no } => {
                if when.evaluate(lookup, age)?.truth() { yes } else { no }.evaluate(lookup, age)?
            }
        })
    }
}

#[derive(Debug)]
pub(crate) struct ScalarFormula {
    expression: Expression,
    inputs: usize,
    lookback: usize,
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
        let lookback = expression.lookback();
        if lookback >= MAX_FORMULA_BARS {
            return Err(invalid("historical formula exceeds the retained bar limit"));
        }
        Ok(Self { expression, inputs: inputs.len(), lookback })
    }

    pub(crate) fn supports_bounded_transform(&self) -> bool {
        self.expression.supports_bounded_transform(false)
    }

    pub(crate) fn supports_state_machine_window(&self) -> bool {
        self.expression.supports_bounded_transform(true)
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
        self.evaluate_with_history(|slot, age| {
            if age == 0 { values[slot] } else { Scalar::Null }
        })
    }

    pub(crate) fn lookback(&self) -> usize {
        self.lookback
    }

    pub(crate) fn input_dependencies(&self) -> Vec<usize> {
        self.dependencies(false)
    }

    pub(crate) fn current_dependencies(&self) -> Vec<usize> {
        self.dependencies(true)
    }

    fn dependencies(&self, current_only: bool) -> Vec<usize> {
        let mut slots = Vec::new();
        self.expression.collect_inputs(&mut slots, current_only);
        slots.sort_unstable();
        slots.dedup();
        slots
    }

    pub(crate) fn evaluate_with_history<'a>(
        &'a self, lookup: impl Fn(usize, usize) -> Scalar<'a>,
    ) -> Result<Scalar<'a>> {
        self.expression.evaluate(&lookup, 0)
    }
}

#[derive(Clone, Debug)]
enum Token<'a> {
    Identifier(&'a str),
    Text(&'a str),
    Number(f64, bool),
    Arithmetic(Arithmetic),
    Compare(Compare),
    Left,
    Right,
    OpenBracket,
    CloseBracket,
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
            b'0'..=b'9' | b'.' => {
                let length = source.bytes().take_while(|byte| byte.is_ascii_digit() || *byte == b'.').count();
                let literal = &source[..length];
                let parsed = literal.parse::<f64>()?;
                if !parsed.is_finite() {
                    return Err(invalid("nonfinite historical formula literal"));
                }
                source = &source[length..];
                Token::Number(parsed, !literal.contains('.'))
            }
            b'a'..=b'z' | b'A'..=b'Z' | b'_' => {
                let length = source.bytes().take_while(|byte| {
                    byte.is_ascii_alphanumeric() || matches!(*byte, b'_' | b'.')
                }).count();
                let name = &source[..length];
                source = &source[length..];
                if name == "in" {
                    Token::Compare(Compare::In)
                } else if name == "not"
                    && let Some(after) = source.trim_start().strip_prefix("in")
                    && after.starts_with(|c: char| !c.is_ascii_alphanumeric() && c != '_' && c != '.')
                {
                    source = after;
                    Token::Compare(Compare::NotIn)
                } else {
                    Token::Identifier(name)
                }
            }
            b'*' if source.starts_with("**") => {
                source = &source[2..];
                Token::Arithmetic(Arithmetic::Power)
            }
            b'+' | b'-' | b'*' | b'/' | b'(' | b')' | b'[' | b']' | b',' => {
                source = &source[1..];
                match current {
                    b'+' => Token::Arithmetic(Arithmetic::Add),
                    b'-' => Token::Arithmetic(Arithmetic::Subtract),
                    b'*' => Token::Arithmetic(Arithmetic::Multiply),
                    b'/' => Token::Arithmetic(Arithmetic::Divide),
                    b'(' => Token::Left,
                    b')' => Token::Right,
                    b'[' => Token::OpenBracket,
                    b']' => Token::CloseBracket,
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
    fn input(&self, name: &str) -> Result<usize> {
        self.inputs.iter().position(|&slot| slot == name)
            .ok_or_else(|| invalid(format!("unknown historical formula input {name}")))
    }

    fn call(&mut self, name: &str, depth: usize) -> Result<Expression> {
        self.tokens.next();
        if name == "shift" {
            let expression = self.expression(0, depth + 1)?;
            let (Some(Token::Comma), Some(Token::Number(age, true)), Some(Token::Right)) =
                (self.tokens.next(), self.tokens.next(), self.tokens.next())
            else { return Err(invalid("historical shift requires a causal literal offset")); };
            if !(0.0..MAX_FORMULA_BARS as f64).contains(&age) {
                return Err(invalid("historical shift requires a causal literal offset"));
            }
            return Ok(Expression::Lag(Box::new(expression), age as usize));
        }
        if let Some(function) = WindowFunction::parse(name) {
            let (
                Some(Token::Identifier(input)), Some(Token::Comma),
                Some(Token::Number(length, true)), Some(Token::Right),
            ) = (self.tokens.next(), self.tokens.next(), self.tokens.next(), self.tokens.next()) else {
                return Err(invalid("historical windows require a feature name and literal length"));
            };
            if !(1.0..=MAX_FORMULA_BARS as f64).contains(&length) {
                return Err(invalid("invalid historical window length"));
            }
            return Ok(Expression::Window { function, input: self.input(input)?, length: length as usize });
        }
        let function = ScalarFunction::parse(name)
            .ok_or_else(|| invalid(format!("historical scalar formula function unsupported: {name}")))?;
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
            Some(Token::Identifier("True" | "true")) => Expression::Boolean(true),
            Some(Token::Identifier("False" | "false")) => Expression::Boolean(false),
            Some(Token::Identifier(name)) if matches!(self.tokens.peek(), Some(Token::Left)) => {
                self.call(name, depth)?
            }
            Some(Token::Identifier(name)) => Expression::Input(self.input(name)?),
            Some(Token::Number(value, _)) => Expression::Number(value),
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
        while matches!(self.tokens.peek(), Some(Token::OpenBracket)) {
            self.tokens.next();
            if matches!(self.tokens.peek(), Some(Token::Identifier(_) | Token::Text(_))) {
                let key = self.expression(0, depth + 1)?;
                if !matches!(self.tokens.next(), Some(Token::CloseBracket)) {
                    return Err(invalid("missing closing bracket in historical formula"));
                }
                left = Expression::Lookup { map: Box::new(left), key: Box::new(key) };
                continue;
            }
            let age = match self.tokens.next() {
                Some(Token::Number(0.0, true)) => 0,
                Some(Token::Arithmetic(Arithmetic::Subtract)) => match self.tokens.next() {
                    Some(Token::Number(value, true)) if (1.0..MAX_FORMULA_BARS as f64).contains(&value) => value as usize,
                    _ => return Err(invalid("invalid historical formula lag")),
                },
                _ => return Err(invalid("historical formula requires a causal literal offset")),
            };
            if !matches!(self.tokens.next(), Some(Token::CloseBracket)) {
                return Err(invalid("missing closing bracket in historical formula"));
            }
            left = Expression::Lag(Box::new(left), age);
        }
        loop {
            let rank = match self.tokens.peek() {
                Some(Token::Identifier("or")) => 1,
                Some(Token::Identifier("if")) => 0,
                Some(Token::Identifier("and")) => 2,
                Some(Token::Compare(_)) => 4,
                Some(Token::Arithmetic(Arithmetic::Add | Arithmetic::Subtract)) => 5,
                Some(Token::Arithmetic(Arithmetic::Multiply | Arithmetic::Divide)) => 6,
                Some(Token::Arithmetic(Arithmetic::Power)) => 8,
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
                    left: Box::new(left), right: Box::new(self.expression(
                        if matches!(operator, Arithmetic::Power) { rank } else { rank + 1 }, depth + 1)?), operator,
                },
                Token::Identifier("if") => {
                    let when = self.expression(1, depth + 1)?;
                    if !matches!(self.tokens.next(), Some(Token::Identifier("else"))) {
                        return Err(invalid("historical conditional expression requires else"));
                    }
                    Expression::Conditional {
                        when: Box::new(when), yes: Box::new(left), no: Box::new(self.expression(0, depth + 1)?),
                    }
                }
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
    fn numeric_operations_accept_decimal_feature_strings() {
        let names = &["input.mean", "input.zscore", "input.time"];
        let formula = ScalarFormula::compile(
            "input.mean + abs(input.zscore) == 12.5 and input.zscore < 0 and input.time == '09:35:00'",
            names,
        ).unwrap();
        let row = [Scalar::Text("10"), Scalar::Text("-2.5"), Scalar::Text("09:35:00")];
        assert_eq!(formula.evaluate(&row).unwrap(), Scalar::Bool(true));
        let passthrough = ScalarFormula::compile("input.mean", names).unwrap();
        assert_eq!(passthrough.evaluate(&row).unwrap(), Scalar::Text("10"));
    }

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

    #[test]
    fn execution_feedback_membership_and_conditional_keep_scalar_types() {
        let formula = ScalarFormula::compile(
            "'filled' if reference in refs and 'rejected' not in refs else ('waiting' if not refs else 'other')",
            &["reference", "refs"],
        ).unwrap();
        let received = vec![String::from("entry:filled")];
        assert_eq!(formula.evaluate(&[Scalar::Text("entry:filled"), Scalar::TextList(&received)]).unwrap(), Scalar::Text("filled"));
        assert_eq!(formula.evaluate(&[Scalar::Text("entry:missing"), Scalar::TextList(&received)]).unwrap(), Scalar::Text("other"));
        assert_eq!(formula.evaluate(&[Scalar::Text("entry:filled"), Scalar::TextList(&[])]).unwrap(), Scalar::Text("waiting"));
    }

    #[test]
    fn offsets_completed_windows_and_preserves_incomplete_window_rules() {
        let evaluate = |source, through| {
            let formula = ScalarFormula::compile(source, &["volume"]).unwrap();
            let data = [2.0, 6.0, 10.0];
            formula.evaluate_with_history(|_, age| {
                (through as usize).checked_sub(age)
                    .map_or(Scalar::Null, |index| Scalar::Number(data[index]))
            }).unwrap().number()
        };
        assert_eq!(evaluate("highest(volume, 7)", 0), Some(2.0));
        assert_eq!(evaluate("lowest(volume, 7)[-1]", 2), Some(2.0));
        assert_eq!(evaluate("volume / rolling_mean(volume, 2)[-1]", 1), None);
        assert_eq!(evaluate("volume / rolling_mean(volume, 2)[-1]", 2), Some(2.5));
        assert_eq!(evaluate("rolling_sum(volume, 3)", 2), Some(18.0));
        assert_eq!(evaluate("rolling_std(volume, 2)", 2), Some(2.0));
        assert_eq!(evaluate("rolling_wma(volume, 2)", 2), Some(26.0 / 3.0));
        let formula = ScalarFormula::compile("rolling_mean(volume, 20)[-1]", &["volume"]).unwrap();
        assert_eq!(formula.lookback(), 20);
        assert!(!formula.supports_bounded_transform());
        for invalid in ["volume[1]", "volume[-1.0]", "highest(volume[-1], 5)", "highest(volume, 2.0)"] {
            assert!(ScalarFormula::compile(invalid, &["volume"]).is_err(), "{invalid}");
        }
    }
}
