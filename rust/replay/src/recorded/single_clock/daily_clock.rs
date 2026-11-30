use chrono::{DateTime, Timelike};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::{Result, invalid};

use super::super::{Bar, EXPLICIT_END, account::utc_clock};

pub(in crate::recorded) const WIRE_BYTES: usize = 56;
pub(in crate::recorded) const MAX_EVIDENCE_BYTES: usize = 32_768;

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Evidence {
    pub(in crate::recorded) daily_clock_proof: Value,
    pub(in crate::recorded) daily_clock_receipt: Value,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Owner {
    daily_clock_owner_ref: String,
    source_version_id: String,
    pub(super) owner_hash: String,
}

impl Owner {
    pub(super) fn validate(&self, config: &Value) -> Result<()> {
        if self.daily_clock_owner_ref.is_empty()
            || self.source_version_id.is_empty()
            || config["ownerRef"] != self.daily_clock_owner_ref
            || config["sourceVersionId"] != self.source_version_id
            || self.owner_hash.len() != 64
            || !self.owner_hash.bytes().all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        {
            return Err(invalid("daily_clock_owner_receipt_mismatch"));
        }
        Ok(())
    }
}

#[derive(Clone, Copy)]
pub(in crate::recorded) struct Row {
    pub(in crate::recorded) open: i64,
    pub(super) available: i64,
    pub(in crate::recorded) expected: Option<i64>,
    proof: [u8; 32],
}

impl Row {
    pub(in crate::recorded) fn decode(label: i64, bytes: &[u8]) -> Result<Self> {
        let open = i64::from_le_bytes(bytes[..8].try_into()?);
        let available = i64::from_le_bytes(bytes[8..16].try_into()?);
        let next = i64::from_le_bytes(bytes[16..24].try_into()?);
        let expected = (next != 0).then_some(next);
        let proof = bytes[24..].try_into()?;
        if !(label - 86_400..label + 86_400).contains(&open) || available < label
            || open >= available || open % 60 != 0 || DateTime::from_timestamp(available, 0).is_none()
            || expected.is_some_and(|time| time < available || time % 60 != 0 || DateTime::from_timestamp(time, 0).is_none())
        {
            return Err(invalid("daily_clock_row_execution_clock_invalid"));
        }
        Ok(Self { open, available, expected, proof })
    }

    pub(super) fn opening_view(self, bar: Bar) -> Bar {
        let clock = DateTime::from_timestamp(self.open, 0).expect("validated daily opening clock");
        let local = clock.with_timezone(&chrono_tz::America::New_York);
        Bar {
            start: self.open, end: self.open, high: bar.open, low: bar.open, close: bar.open, volume: 0.0,
            ny_close_second: local.num_seconds_from_midnight() as i32, ..bar
        }
    }

    pub(super) fn closing_view(self, bar: Bar) -> Bar {
        let clock = DateTime::from_timestamp(self.available, 0).expect("validated daily close clock");
        let local = clock.with_timezone(&chrono_tz::America::New_York);
        Bar {
            start: self.available, end: self.available, ny_close_second: local.num_seconds_from_midnight() as i32,
            source_flags: bar.source_flags | EXPLICIT_END, ..bar
        }
    }

    pub(in crate::recorded) fn validate_evidence(self, label: i64, evidence: &Evidence) -> Result<()> {
        let proof = &evidence.daily_clock_proof;
        let epoch = |field: &str| {
            proof[field].as_str().and_then(|time| DateTime::parse_from_rfc3339(time).ok())
                .filter(|time| time.timestamp_subsec_nanos() == 0).map(|time| time.timestamp())
        };
        if evidence.daily_clock_receipt["proof"] != *proof || proof["proofHash"] != self.proof_hash()
            || epoch("tradeDateLabel") != Some(label)
            || epoch("firstMinuteTime") != Some(self.open)
            || epoch("availableAt") != Some(self.available)
        {
            return Err(invalid("daily_clock_row_receipt_mismatch"));
        }
        Ok(())
    }

    fn proof_hash(self) -> String {
        self.proof.iter().map(|byte| format!("{byte:02x}")).collect()
    }

    pub(super) fn bind_signal(self, signal: &mut Value, label: i64, owner: &Owner) -> bool {
        let Some(expected) = self.expected else { return false };
        signal["timestamp"] = json!(utc_clock(self.available));
        signal["metadata"]["nextBarOpenContract"] = json!("exact_next_open.v1");
        signal["metadata"]["expectedNextBarOpenEpoch"] = json!(expected as f64);
        signal["metadata"]["dailyExecutionClock"] = json!({
            "schemaVersion":"daily-execution-clock.v1","ownerHash":owner.owner_hash,"sourceProofHash":self.proof_hash(),
            "signalAvailableAt":utc_clock(self.available).replace("+00:00","Z"),
            "sourceTradeDateLabel":utc_clock(label).replace("+00:00","Z"),
        });
        true
    }
}
