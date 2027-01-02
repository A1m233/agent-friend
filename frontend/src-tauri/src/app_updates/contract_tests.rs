//! The Bridge consumes these snapshots and sends the cancellation in this fixture.
use super::{download, State, UpdateRequest};
use serde_json::{json, Value};
use std::{path::Path, time::Instant};

fn manual_snapshot(s: &mut State) -> Value {
    let view = s.publish();
    json!({"manualPending":view.manual_pending,"manualRequest":view.manual_request})
}

#[test]
fn native_request_matches_bridge_contract_and_ignores_a_late_cancel() {
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../agent_bridge/tests/fixtures/manual_update.json"
    ))
    .unwrap();
    let target = download::fixture();
    let mut state = State::default();
    state.view.supported = true;
    state.view.auto_update = true;
    state.set_target(Some(target.clone()), true);
    let accept = |s: &mut State, source: &str| {
        s.accept_request(
            &target,
            UpdateRequest::Conversation(source.into()),
            0,
            None,
            Path::new("."),
        )
        .unwrap();
        manual_snapshot(s)
    };
    let pending = accept(&mut state, "first");
    let id = pending["manualRequest"]["id"].as_str().unwrap();
    assert_eq!(id.len(), 32);
    assert!(id
        .bytes()
        .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
    let normalized = |mut view: Value| {
        assert_eq!(view["manualRequest"]["id"], id);
        view["manualRequest"]["id"] = fixture["cancel"]["requestId"].clone();
        view
    };
    assert_eq!(normalized(pending.clone()), fixture["pending"]);
    let cancel = |s: &mut State| {
        let version = fixture["cancel"]["targetVersion"].as_str().unwrap();
        s.control_request(version, id, false, None, Instant::now())
    };
    cancel(&mut state).unwrap();
    assert_eq!(
        normalized(manual_snapshot(&mut state)),
        fixture["cancelled"]
    );
    assert!(state.view.auto_update);
    let replacement = accept(&mut state, "second");
    assert_ne!(replacement["manualRequest"]["id"], id);
    assert!(cancel(&mut state).is_err());
    assert_eq!(manual_snapshot(&mut state), replacement);
}
