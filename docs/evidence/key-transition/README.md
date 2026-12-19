# Updater key transition (2026-12-19)

`companion-beta12-signed-candidate-previous-key.json` is the public signed proof for 2.0.0-beta.12, made with the
previous updater key (SHA-256 `5794736c840c7c09a49396e60cd569ff6b5f24f872eb0318ed95d55c16616ecf`). That key's passphrase
was lost with the retired marketdev host, so it can no longer sign. It is kept unmodified for history.

`desktop/src-tauri/updater-public-key.txt` now carries a new key
(`ba425eb54fda43f06c7354c66eed4f130b4721537f883b2f3c6ca89386f3bdd5`). Installs holding the previous key cannot verify
updates signed by the new key, so 2.0.0-beta.13 is delivered once as a manual installer; updates after that are
automatic. Signature verification stays mandatory everywhere.

The canonical proof path `docs/evidence/companion-v2-signed-candidate.json` is intentionally absent from the payload
commit, as it was for the first signed beta: the signed-update job selects nothing to verify. The beta.13 proof is added in
a later harness commit after the exact payload installer is signed, and that job then verifies it with the real SDK.
