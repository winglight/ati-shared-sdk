//! Base-ten arithmetic for workflow operators that publish Decimal strings.

use std::{cmp::Ordering, str::FromStr};

use num_bigint::BigInt;
use num_integer::Integer;
use num_traits::{Signed, ToPrimitive, Zero};

#[derive(Clone)]
pub(super) struct Decimal {
    coefficient: BigInt,
    exponent: i32,
}

fn power(exponent: i32) -> BigInt {
    BigInt::from(10).pow(u32::try_from(exponent).expect("nonnegative decimal shift"))
}

fn digits(coefficient: &BigInt) -> i32 {
    coefficient.magnitude().to_str_radix(10).len() as i32
}

fn rounded_quotient(numerator: &BigInt, denominator: &BigInt) -> BigInt {
    let (mut quotient, remainder) = numerator.div_rem(denominator);
    let relation = (remainder.abs() * 2u8).cmp(&denominator.abs());
    if relation == Ordering::Greater || relation == Ordering::Equal && quotient.is_odd() {
        quotient += numerator.signum() * denominator.signum();
    }
    quotient
}

impl FromStr for Decimal {
    type Err = ();

    fn from_str(value: &str) -> Result<Self, Self::Err> {
        let text = value.trim().replace('_', "");
        let (mantissa, scientific) = text.split_once(['e', 'E']).unwrap_or((&text, "0"));
        let scientific = scientific.parse::<i32>().map_err(|_| ())?;
        let (integer, fractional) = mantissa.split_once('.').unwrap_or((mantissa, ""));
        let unsigned = integer.strip_prefix(['-', '+']).unwrap_or(integer);
        if (unsigned.is_empty() && fractional.is_empty())
            || !unsigned.bytes().chain(fractional.bytes()).all(|byte| byte.is_ascii_digit())
        {
            return Err(());
        }
        let exponent = scientific.checked_sub(fractional.len().try_into().map_err(|_| ())?).ok_or(())?;
        // Studio Decimal operators inherit the standard Decimal context's exponent range.
        if !(-1_000_033..=999_999).contains(&exponent) {
            return Err(());
        }
        let mut coefficient = format!("{unsigned}{fractional}").parse::<BigInt>().map_err(|_| ())?;
        if integer.starts_with('-') {
            coefficient = -coefficient;
        }
        Ok(Self { coefficient, exponent })
    }
}

impl From<usize> for Decimal {
    fn from(value: usize) -> Self {
        Self { coefficient: BigInt::from(value), exponent: 0 }
    }
}

impl Decimal {
    pub(super) fn integral_i64(&self) -> Option<i64> {
        if self.exponent >= 0 {
            return (&self.coefficient * power(self.exponent)).to_i64();
        }
        let (number, remainder) = self.coefficient.div_rem(&power(-self.exponent));
        remainder.is_zero().then(|| number.to_i64()).flatten()
    }

    pub(super) fn floor_i64(&self) -> Option<i64> {
        if self.exponent >= 0 {
            (&self.coefficient * power(self.exponent)).to_i64()
        } else {
            self.coefficient.div_floor(&power(-self.exponent)).to_i64()
        }
    }

    pub(super) fn is_zero(&self) -> bool {
        self.coefficient.is_zero()
    }

    pub(super) fn is_positive(&self) -> bool {
        self.coefficient.is_positive()
    }

    fn round(mut self, precision: i32) -> Self {
        let shift = digits(&self.coefficient) - precision;
        if shift > 0 {
            self.coefficient = rounded_quotient(&self.coefficient, &power(shift));
            self.exponent += shift;
        }
        self
    }

    pub(super) fn add(&self, other: &Self, precision: i32) -> Self {
        let exponent = self.exponent.min(other.exponent);
        let coefficient = &self.coefficient * power(self.exponent - exponent)
            + &other.coefficient * power(other.exponent - exponent);
        Self { coefficient, exponent }.round(precision)
    }

    pub(super) fn subtract(&self, other: &Self, precision: i32) -> Self {
        self.add(&Self { coefficient: -&other.coefficient, exponent: other.exponent }, precision)
    }

    pub(super) fn multiply(&self, other: &Self, precision: i32) -> Self {
        Self {
            coefficient: &self.coefficient * &other.coefficient,
            exponent: self.exponent + other.exponent,
        }.round(precision)
    }

    pub(super) fn divide(&self, other: &Self, precision: i32) -> Self {
        if self.is_zero() {
            return Self::from(0);
        }
        let magnitude = digits(&self.coefficient) - digits(&other.coefficient);
        let cmp = if magnitude >= 0 {
            self.coefficient.abs().cmp(&(other.coefficient.abs() * power(magnitude)))
        } else {
            (self.coefficient.abs() * power(-magnitude)).cmp(&other.coefficient.abs())
        };
        let shift = precision - 1 - magnitude + i32::from(cmp.is_lt());
        let coefficient = if shift >= 0 {
            rounded_quotient(&(&self.coefficient * power(shift)), &other.coefficient)
        } else {
            rounded_quotient(&self.coefficient, &(&other.coefficient * power(-shift)))
        };
        Self { coefficient, exponent: self.exponent - other.exponent - shift }
    }

    pub(super) fn sqrt(&self, precision: i32) -> Self {
        if self.is_zero() {
            return Self::from(0);
        }
        let magnitude = digits(&self.coefficient) + self.exponent - 1;
        let exponent = magnitude.div_euclid(2) + 1 - precision;
        let shift = self.exponent - 2 * exponent;
        let (numerator, denominator) = if shift >= 0 {
            (&self.coefficient * power(shift), BigInt::from(1))
        } else {
            (self.coefficient.clone(), power(-shift))
        };
        let mut coefficient = (&numerator / &denominator).sqrt();
        let midpoint = &coefficient * 2u8 + 1u8;
        let compared = (numerator * 4u8).cmp(&(&midpoint * &midpoint * denominator));
        if compared.is_gt() || compared.is_eq() && coefficient.is_odd() {
            coefficient += 1u8;
        }
        Self { coefficient, exponent }
    }

    pub(super) fn text(&self) -> String {
        if self.is_zero() {
            return "0".to_owned();
        }
        let mut digits = self.coefficient.magnitude().to_str_radix(10);
        if self.exponent >= 0 {
            digits.push_str(&"0".repeat(self.exponent as usize));
        } else {
            let places = (-self.exponent) as usize;
            if places >= digits.len() {
                digits = format!("0.{}{digits}", "0".repeat(places - digits.len()));
            } else {
                digits.insert(digits.len() - places, '.');
            }
            digits.truncate(digits.trim_end_matches('0').trim_end_matches('.').len());
        }
        if self.coefficient.is_negative() {
            digits.insert(0, '-');
        }
        digits
    }
}
