"""Persisted JSON documents that can carry references across sessions."""

DOCUMENTS = """
    SELECT NULL AS session_id, payload_json AS document FROM revisions
    UNION ALL SELECT session_id, payload_json FROM session_events
    UNION ALL SELECT session_id, payload_json FROM checkpoints
    UNION ALL SELECT CASE WHEN scope = 'session' THEN scope_key END, payload_json FROM plugin_state
    UNION ALL SELECT session_id, payload_json FROM session_state_history
    UNION ALL SELECT session_id, arguments_json FROM action_confirmations
    UNION ALL SELECT session_id, ui_data_json FROM action_confirmations
    UNION ALL SELECT session_id, payload_json FROM continuations
    UNION ALL SELECT session_id, payload_json FROM background_actions
    UNION ALL SELECT session_id, authority_json FROM background_actions
    UNION ALL SELECT session_id, claim_json FROM background_actions
    UNION ALL SELECT session_id, json_quote(error) FROM background_actions
    UNION ALL SELECT session_id, payload_json FROM wakeups
    UNION ALL SELECT session_id, json_quote(replacement) FROM window_projections
"""
