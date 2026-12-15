pub(super) fn parts(value: f64) -> Option<(i128,i128)> {
    let text=value.to_string();
    text_parts(&text)
}

pub(super) fn text_parts(text: &str) -> Option<(i128,i128)> {
    let unsigned=text.strip_prefix('-').unwrap_or(&text);
    let (whole,fraction)=unsigned.split_once('.').unwrap_or((unsigned,""));
    let scale=10i128.checked_pow(fraction.len().try_into().ok()?)?;
    let whole=whole.parse::<i128>().ok()?.checked_mul(scale)?;
    let fraction=if fraction.is_empty() {0} else {fraction.parse::<i128>().ok()?};
    let coefficient=whole.checked_add(fraction)?;
    Some((if text.starts_with('-') {-coefficient} else {coefficient},scale))
}

pub(super) fn render(units: i128, scale: i128) -> String {
    if scale == 1 { return units.to_string(); }
    let sign = if units < 0 { "-" } else { "" };
    let whole = units.unsigned_abs() / scale as u128;
    let rest = units.unsigned_abs() % scale as u128;
    let digits = (scale as u128).ilog10() as usize;
    format!("{sign}{whole}.{rest:0digits$}").trim_end_matches('0').trim_end_matches('.').to_owned()
}
