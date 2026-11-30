/// Exact dyadic totals for the two statistics.mean calls in the Python oracle.
/// The common case aligns prices once and performs one integer addition per draw.
pub(super) struct Means {
    integers: Vec<i128>,
    values: Vec<f64>,
    exponent: i32,
}

impl Means {
    pub(super) fn new(values: Vec<f64>) -> Self {
        let terms: Vec<_> = values.iter().copied().map(decompose).collect();
        let exponent = terms.iter().filter(|&&(coefficient, _)| coefficient != 0)
            .map(|&(_, exponent)| exponent).min().unwrap_or(0);
        let count_bits = values.len().next_power_of_two().trailing_zeros();
        let integers = terms.into_iter().map(|(term, shift)| {
            if term == 0 { return Some(0); }
            let shift = (shift - exponent) as u32;
            let bits = i128::BITS - term.unsigned_abs().leading_zeros();
            if shift + bits + count_bits >= i128::BITS { None } else { Some(term << shift) }
        }).collect::<Option<Vec<_>>>().unwrap_or_default();
        Self { integers, values, exponent }
    }

    pub(super) fn mean(&self, indices: &[usize]) -> f64 {
        if self.integers.is_empty() {
            return compensated(indices.iter().map(|&index| self.values[index])) / indices.len() as f64;
        }
        let total: i128 = indices.iter().map(|&index| self.integers[index]).sum();
        divide(total, indices.len() as u128, self.exponent)
    }
}

fn decompose(value: f64) -> (i128, i32) {
    let bits = value.to_bits();
    let mantissa = bits & ((1 << 52) - 1);
    let exponent = ((bits >> 52) & 0x7ff) as i32;
    let coefficient = if exponent == 0 { mantissa } else { mantissa | (1 << 52) };
    let coefficient = if value.is_sign_negative() { -(coefficient as i128) } else { coefficient as i128 };
    (coefficient, exponent.max(1) - 1023 - 52)
}

fn divide(value: i128, denominator: u128, exponent: i32) -> f64 {
    if value == 0 { return 0.0; }
    let numerator = value.unsigned_abs();
    let rank = denominator.leading_zeros() as i32 - numerator.leading_zeros() as i32;
    let below = if rank >= 0 {
        numerator < denominator << rank
    } else {
        numerator << -rank < denominator
    };
    let rank = rank - i32::from(below);
    let scale = (exponent + rank - 52).max(-1074);
    let shift = exponent - scale;
    let (dividend, divisor) = if shift >= 0 { (numerator << shift, denominator) } else { (numerator, denominator << -shift) };
    let (mut quotient, remainder) = (dividend / divisor, dividend % divisor);
    if remainder > divisor - remainder || (remainder == divisor - remainder && quotient & 1 != 0) { quotient += 1; }
    let unit = if scale >= -1022 { f64::from_bits(((scale + 1023) as u64) << 52) }
        else { f64::from_bits(1 << (scale + 1074)) };
    let result = quotient as f64 * unit;
    if value.is_negative() { -result } else { result }
}

fn compensated(source: impl IntoIterator<Item = f64>) -> f64 {
    let (mut sum, mut error) = (0.0f64, 0.0);
    for item in source {
        let next = sum + item;
        error += if sum.abs() >= item.abs() { (sum - next) + item } else { (item - next) + sum };
        sum = next;
    }
    sum + error
}
