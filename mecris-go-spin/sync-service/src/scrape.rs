//! Reading Clozemaster and Beeminder answers. A value that could not be read is None or
//! an error here, never a 0: a made-up 0 would be stored and pushed as a real count.
//!
//! Pure functions only.

use serde_json::Value;

/// Cards ready for review. None unless the dashboard gives a whole number of 0 or more.
pub fn review_count(pairing: &Value) -> Option<i32> {
    pairing.get("numReadyForReview").and_then(Value::as_i64).and_then(|n| i32::try_from(n).ok()).filter(|n| *n >= 0)
}

/// The dashboard's React props that hold the languages: the first `data-react-props`
/// attribute, HTML-unescaped and parsed, with at least one entry in `languagePairings`.
/// A login page, an error page or a changed layout is an error, not an empty dashboard.
pub fn dashboard_props(html: &str) -> anyhow::Result<Value> {
    let re = regex::Regex::new(r#"data-react-props="([^"]*)""#)?;
    let found = re.captures_iter(html)
        .filter_map(|c| serde_json::from_str::<Value>(&html_escape::decode_html_entities(c.get(1)?.as_str())).ok())
        .find(|v| v.get("languagePairings").and_then(Value::as_array).is_some_and(|l| !l.is_empty()));
    found.ok_or_else(|| anyhow::anyhow!("no languages on the dashboard"))
}

/// (tomorrow, next 7 days) from a more-stats answer. None when the forecast could not be
/// read; an empty forecast is a real (0, 0).
pub fn forecast(status: u16, body: &str) -> Option<(i32, i32)> {
    if !(200..300).contains(&status) { return None; }
    let data: Value = serde_json::from_str(body).ok()?;
    let days = data.get("reviewForecast")?.as_array()?;
    let count = |v: &Value| v.get("count").and_then(Value::as_i64).unwrap_or_else(|| v.as_i64().unwrap_or(0)) as i32;
    Some((days.first().map(count).unwrap_or(0), days.iter().take(7).map(count).sum()))
}

/// Beeminder's goal JSON, or None when the answer is not a usable goal. An error answer
/// is JSON too, and without this check it reads as safebuf 0 with nothing due.
pub fn goal_json(status: u16, body: &str) -> Option<Value> {
    if !(200..300).contains(&status) { return None; }
    let data: Value = serde_json::from_str(body).ok()?;
    let number = |k: &str| data.get(k).is_some_and(Value::is_number);
    (number("safebuf") && number("curval") && number("yaw")).then_some(data)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_count_is_a_whole_number_or_nothing() {
        assert_eq!(review_count(&json!({"numReadyForReview": 42})), Some(42));
        assert_eq!(review_count(&json!({"numReadyForReview": 0})), Some(0), "a real 0 is a count");
        for bad in [json!({}), json!({"numReadyForReview": null}), json!({"numReadyForReview": "42"}), json!({"numReadyForReview": 4.5}), json!({"numReadyForReview": -1}), json!({"numReadyForReview": 5_000_000_000i64})] {
            assert_eq!(review_count(&bad), None, "{bad}");
        }
    }

    #[test]
    fn dashboard_props_finds_the_component_with_languages() {
        let html = r#"<div data-react-props="{&quot;user&quot;:1}"></div><div data-react-class="DashboardV5" data-react-props="{&quot;languagePairings&quot;:[{&quot;slug&quot;:&quot;ara-eng&quot;}]}"></div>"#;
        assert_eq!(dashboard_props(html).unwrap()["languagePairings"][0]["slug"], "ara-eng");
    }

    #[test]
    fn a_page_without_languages_is_an_error() {
        for html in ["", "<html>Log in</html>", r#"<div data-react-props="{&quot;user&quot;:1}">"#, r#"<div data-react-props="{&quot;languagePairings&quot;:[]}">"#, r#"<div data-react-props="not json">"#] {
            assert!(dashboard_props(html).is_err(), "{html}");
        }
    }

    #[test]
    fn a_forecast_is_read_or_missing_never_a_made_up_zero() {
        assert_eq!(forecast(200, r#"{"reviewForecast":[{"count":3},4,5,6,7,8,9,100]}"#), Some((3, 42)));
        assert_eq!(forecast(200, r#"{"reviewForecast":[]}"#), Some((0, 0)), "an empty forecast is real");
        for (status, body) in [(500, r#"{"reviewForecast":[1]}"#), (429, "{}"), (200, "<html>"), (200, "{}"), (200, r#"{"reviewForecast":null}"#)] {
            assert_eq!(forecast(status, body), None, "{status} {body}");
        }
    }

    #[test]
    fn a_beeminder_error_is_not_a_goal() {
        let good = r#"{"safebuf":0,"curval":12,"yaw":-1,"rate":null}"#;
        assert!(goal_json(200, good).is_some());
        assert!(goal_json(500, good).is_none());
        for body in [r#"{"errors":"not found"}"#, "<html>", r#"{"safebuf":3,"curval":1}"#, r#"{"safebuf":null,"curval":1,"yaw":1}"#] {
            assert!(goal_json(200, body).is_none(), "{body}");
        }
    }
}
