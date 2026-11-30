use crate::{Result, invalid};

pub(super) struct Schedule {
    closes: Vec<i64>,
    end: i64,
}

impl Schedule {
    pub(super) fn compile(closes: Vec<i64>, requested_end: i64) -> Result<Self> {
        if closes.len() < 2 || closes.windows(2).any(|pair| pair[0] >= pair[1])
            || !closes.iter().all(|time| time.rem_euclid(60) == 0)
            || !closes.last().is_some_and(|&time| time > requested_end) {
            return Err(invalid("invalid cash session close calendar"));
        }
        Ok(Self {closes, end: requested_end})
    }

    pub(super) fn deadline(&self, entry: i64) -> Option<i64> {
        self.closes.binary_search(&entry).ok().and_then(|index|self.closes.get(index + 1).copied())
    }

    pub(super) fn admits(&self, entry: i64) -> bool {
        self.deadline(entry).is_some_and(|close| close < self.end)
    }
}
