# Lookup map

Pointers only; read the cited symbol or section.

| Question | Read |
|---|---|
| Server install, DB, `ROOT.xml` | `lib/63-mdm-server.py` — `WAR_NAME`, `BUNDLE_URL`, `ROOT_XML`, `ensure_bundle`, `ensure_db`, `db_password`, `root_xml_password`, `harden_root_xml`, `print_answer_sheet`, `converged` |
| TLS | `lib/64-mdm-tls.py` — `RENEWAL_WRAPPER`, `load_duckdns_token`, `insert_tls_connector`, `verify_8080_untouched`, `verify_https`, `verify_http_8080`, `converged` |
| Baseline, seed scrub | `lib/66-mdm-baseline.py` — `KIOSK_SECRET_KEY`, `ensure_kiosk_password`, `scrub_seed_kiosk_password`, `ensure_units_enabled`, `mdm_timers`, `converged` |
| Enrollment, channel | `lib/67-mdm-provision.py` — `agent_url`, `stage_apk`, `ensure_forwards`, `channel_chain`, `install_channel_unit`, `sync_policy`, `run_enroll`, `run_ensure_channel`, `run_watch_channel` |
| Policy data | `etc/mdm/policy/policy.json` — `schema`, `restrictions`, `apps`, `critical`, `blocked`; `lib/helpers/mdm_policy_data.py` — `REQUIRED_POLICY_KEYS`, `load_policy`, `anti_coupling_violations` |
| Ark admin credential | `ark/scripts/ark/headwind.py` — `hash_password`, `rotate_authtoken`, `set_admin_password`, `reset_admin_password`, `verify_admin_password`, `is_admin_password` |
| Ark preflight | `ark/scripts/ark/preflight.py` — `run`, `PreflightError`, `_gate_line`, `_policy`, `_fetch_payload` |
