# CanonBase Native Windows Bridge (`canonbase-bridge.exe`)

A zero-dependency, single-file (~25 KB) native Windows stdio-to-Streamable-HTTP MCP bridge for non-technical staff using **WorkBuddy**, **Codex**, **Antigravity**, **Claude Desktop**, or **Cursor**.

## Why Native `.NET Framework 4.8` Instead of PyInstaller / Node?

- **Zero runtime installation**: Uses Windows 10/11 built-in `.NET Framework 4.8` — staff never need to install Python, `uv`, or Node.js.
- **Tiny (~25 KB) & instant (~15 ms startup)**: No 30 MB bundle extraction and dramatically lower antivirus false-positive risk than PyInstaller.
- **Proxy-immune**: Explicitly sets `HttpWebRequest.Proxy = null`, preventing Clash / v2rayN / corporate HTTP proxies from hijacking WireGuard or LAN routes.
- **Zero-config JSON sibling**: Reads `canonbase-bridge.json` in the same folder automatically, with built-in `--self-test` verification and optional `fallback_url` failover.

## Build (Windows)

```powershell
pwsh -NoProfile -File tools/windows-bridge/build-bridge.ps1
```

Outputs `dist/bridge/canonbase-bridge.exe`.

## Staff Delivery Bundle

```powershell
uv run canonbase bundle-staff `
  --project demo `
  --role staff_general `
  --staff-name alice `
  --url http://10.66.0.1:18765/mcp/demo `
  --token-env STAFF_ALICE_TOKEN
```

Produces a UTF-8 safe ZIP archive containing `canonbase-bridge.exe`, pre-filled `canonbase-bridge.json`, `一键自检.bat`, and client setup instructions.
