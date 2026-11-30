/// Recursive EMA, seeded at the first observed close like the Shared SDK.
pub struct Ema {
    alpha: f64,
    value: Option<f64>,
}

impl Ema {
    pub fn new(length: u32) -> Self {
        Self {
            alpha: 2.0 / (f64::from(length) + 1.0),
            value: None,
        }
    }

    pub fn update(&mut self, close: f64) -> f64 {
        let value = self.value.map_or(close, |previous| {
            self.alpha * close + (1.0 - self.alpha) * previous
        });
        self.value = Some(value);
        value
    }
}

pub struct Macd {
    fast: Ema,
    slow: Ema,
    signal: Ema,
}

impl Macd {
    pub fn new(fast: u32, slow: u32, signal: u32) -> Self {
        Self {
            fast: Ema::new(fast),
            slow: Ema::new(slow),
            signal: Ema::new(signal),
        }
    }

    pub fn update(&mut self, close: f64) -> (f64, f64) {
        let line = self.fast.update(close) - self.slow.update(close);
        (line, self.signal.update(line))
    }
}

pub struct Rsi {
    length: u32,
    previous: Option<f64>,
    observed: bool,
    count: u32,
    gain: f64,
    loss: f64,
}

impl Rsi {
    pub fn new(length: u32) -> Self {
        Self {
            length,
            previous: None,
            observed: false,
            count: 0,
            gain: 0.0,
            loss: 0.0,
        }
    }

    pub fn update(&mut self, close: f64) -> Option<f64> {
        self.update_optional(Some(close))
    }

    pub(crate) fn update_optional(&mut self, close: Option<f64>) -> Option<f64> {
        let previous = std::mem::replace(&mut self.previous, close);
        if !std::mem::replace(&mut self.observed, true) {
            return None;
        }
        let change = close.zip(previous).map_or(0.0, |(close, previous)| close - previous);
        let (gain, loss) = (change.max(0.0), (-change).max(0.0));
        let length = f64::from(self.length);
        if self.count < self.length {
            self.count += 1;
            self.gain += gain;
            self.loss += loss;
            if self.count < self.length {
                return None;
            }
            self.gain /= length;
            self.loss /= length;
        } else {
            self.gain = (self.gain * (length - 1.0) + gain) / length;
            self.loss = (self.loss * (length - 1.0) + loss) / length;
        }
        Some(if self.loss == 0.0 {
            100.0
        } else {
            100.0 - 100.0 / (1.0 + self.gain / self.loss)
        })
    }
}

/// Wilder ATR using the bar range alone across intraday feed gaps.
pub(crate) struct Atr {
    length: u32,
    interval: i64,
    previous: Option<(i64, f64)>,
    count: u32,
    range_sum: f64,
    running: Option<f64>,
}

impl Atr {
    pub(crate) fn new(length: u32, interval: i64) -> Self {
        Self { length, interval, previous: None, count: 0, range_sum: 0.0, running: None }
    }

    pub(crate) fn update(&mut self, timestamp: i64, high: f64, low: f64, close: f64) -> Option<f64> {
        let mut range = high - low;
        if let Some((last_timestamp, last_close)) = self.previous.replace((timestamp, close))
            && (!(1..86400).contains(&self.interval) || timestamp - last_timestamp <= self.interval * 2)
        {
            range = range.max((high - last_close).abs()).max((low - last_close).abs());
        }
        let length = f64::from(self.length);
        if let Some(running) = self.running {
            self.running = Some((running * (length - 1.0) + range) / length);
        } else {
            self.count += 1;
            self.range_sum += range;
            if self.count == self.length {
                self.running = Some(self.range_sum / length);
            }
        }
        self.running
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn macd_is_available_at_first_close_and_signal_uses_its_line() {
        let mut macd = Macd::new(1, 3, 3);
        assert_eq!(macd.update(10.0), (0.0, 0.0));
        assert_eq!(macd.update(14.0), (2.0, 1.0));
    }

    #[test]
    fn wilder_rsi_has_no_value_before_seed() {
        let mut rsi = Rsi::new(2);
        assert_eq!(rsi.update(10.0), None);
        assert_eq!(rsi.update(12.0), None);
        assert_eq!(rsi.update(11.0), Some(100.0 - 100.0 / 3.0));
        assert_eq!(rsi.update(12.0), Some(80.0));
    }

    #[test]
    fn wilder_atr_keeps_its_average_but_excludes_reopening_gap() {
        let mut atr = Atr::new(2, 300);
        assert_eq!(atr.update(0, 12.0, 10.0, 11.0), None);
        assert_eq!(atr.update(600, 17.0, 16.0, 16.0), Some(4.0));
        assert_eq!(atr.update(1500, 30.0, 28.0, 29.0), Some(3.0));
    }
}
