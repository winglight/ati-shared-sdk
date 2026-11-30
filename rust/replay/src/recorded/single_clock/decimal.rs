pub(super) fn parts(value: f64) -> Option<(i128,i128)> {
    let text=value.to_string();
    let unsigned=text.strip_prefix('-').unwrap_or(&text);
    let (whole,fraction)=unsigned.split_once('.').unwrap_or((unsigned,""));
    let scale=10i128.checked_pow(fraction.len().try_into().ok()?)?;
    let whole=whole.parse::<i128>().ok()?.checked_mul(scale)?;
    let fraction=if fraction.is_empty() {0} else {fraction.parse::<i128>().ok()?};
    let coefficient=whole.checked_add(fraction)?;
    Some((if value.is_sign_negative() {-coefficient} else {coefficient},scale))
}
