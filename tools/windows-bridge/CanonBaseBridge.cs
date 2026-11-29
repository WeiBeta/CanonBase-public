// SPDX-License-Identifier: AGPL-3.0-only
// CanonBase Native Windows Stdio <-> Streamable HTTP MCP Bridge
// Zero-dependency single-file C# 5 source compiled via Windows built-in .NET Framework 4.8 csc.exe (~25 KB exe).
// Features:
// - Immune to system HTTP proxies / Clash / v2rayN (HttpWebRequest.Proxy = null)
// - UTF-8 no-BOM stdio JSON-RPC framing (no Windows codepage corruption)
// - Sibling canonbase-bridge.json auto-discovery + CLI flag / env var overrides
// - Optional fallback_url automatic failover on network error
// - Supports application/json, text/event-stream (SSE), and 202 Accepted notifications
// - Built-in --self-test diagnostic mode for one-click staff verification

using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Text;
using System.Web.Script.Serialization;

namespace CanonBaseBridge
{
    internal sealed class BridgeConfig
    {
        public string Url;
        public string FallbackUrl;
        public string Token;
        public int TimeoutSec;
        public string DebugLog;
        public string ConfigSource;

        public BridgeConfig()
        {
            Url = "";
            FallbackUrl = "";
            Token = "";
            TimeoutSec = 120;
            DebugLog = "";
            ConfigSource = "default";
        }
    }

    internal sealed class HttpForwardResult
    {
        public int StatusCode;
        public string ContentType;
        public string Body;
        public string SessionId;
    }

    internal static class Program
    {
        private static readonly Encoding Utf8NoBom = new UTF8Encoding(false);
        private static readonly object LogLock = new object();
        private static string _debugLogPath = "";
        private static string _sessionId = "";

        private static JavaScriptSerializer CreateSerializer()
        {
            JavaScriptSerializer ser = new JavaScriptSerializer();
            ser.MaxJsonLength = 64 * 1024 * 1024;
            ser.RecursionLimit = 256;
            return ser;
        }

        private static void ConfigureTlsAndHttp()
        {
            ServicePointManager.DefaultConnectionLimit = 16;
            ServicePointManager.Expect100Continue = false;
            try
            {
                // TLS 1.2 (3072) + TLS 1.3 (12288)
                ServicePointManager.SecurityProtocol = (SecurityProtocolType)(3072 | 12288);
            }
            catch
            {
                try
                {
                    ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072;
                }
                catch
                {
                    // Fallback to OS default
                }
            }
        }

        private static void DebugLog(string message)
        {
            if (string.IsNullOrEmpty(_debugLogPath))
            {
                return;
            }
            try
            {
                lock (LogLock)
                {
                    string dir = Path.GetDirectoryName(_debugLogPath);
                    if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
                    {
                        Directory.CreateDirectory(dir);
                    }
                    string line = string.Format(
                        "[{0}] {1}{2}",
                        DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.fffZ"),
                        message,
                        Environment.NewLine
                    );
                    File.AppendAllText(_debugLogPath, line, Utf8NoBom);
                }
            }
            catch
            {
                // Never break MCP stdio on debug log I/O failure
            }
        }

        private static void PrintUsage()
        {
            Console.Error.WriteLine("CanonBase Native Windows MCP Bridge v1.1.0");
            Console.Error.WriteLine("Usage: canonbase-bridge.exe [options]");
            Console.Error.WriteLine("  --config <path>         JSON config path (default: sibling canonbase-bridge.json)");
            Console.Error.WriteLine("  --url <url>             Primary Streamable HTTP MCP URL");
            Console.Error.WriteLine("  --fallback-url <url>    Optional fallback MCP URL on network error");
            Console.Error.WriteLine("  --token <token>         Bearer token (prefer config file or --token-env)");
            Console.Error.WriteLine("  --token-env <name>      Environment variable name holding Bearer token");
            Console.Error.WriteLine("  --timeout <sec>         HTTP timeout in seconds (default: 120)");
            Console.Error.WriteLine("  --debug-log <path>      Optional redacted debug log file path");
            Console.Error.WriteLine("  --self-test             Run live initialize + tools/list connectivity check");
            Console.Error.WriteLine("  --help                  Show this help message");
        }

        private static string GetStringField(Dictionary<string, object> dict, string key)
        {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null)
            {
                return val.ToString().Trim();
            }
            return "";
        }

        private static int GetIntField(Dictionary<string, object> dict, string key, int fallback)
        {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null)
            {
                int parsed;
                if (int.TryParse(val.ToString(), out parsed) && parsed > 0)
                {
                    return parsed;
                }
            }
            return fallback;
        }

        private static void LoadConfigFile(string path, BridgeConfig cfg)
        {
            string text = File.ReadAllText(path, Encoding.UTF8);
            JavaScriptSerializer ser = CreateSerializer();
            Dictionary<string, object> data = ser.Deserialize<Dictionary<string, object>>(text);
            if (data == null)
            {
                return;
            }
            string url = GetStringField(data, "url");
            if (!string.IsNullOrEmpty(url)) cfg.Url = url;

            string fb = GetStringField(data, "fallback_url");
            if (!string.IsNullOrEmpty(fb)) cfg.FallbackUrl = fb;

            string tok = GetStringField(data, "token");
            if (!string.IsNullOrEmpty(tok)) cfg.Token = tok;

            string tokEnv = GetStringField(data, "token_env");
            if (string.IsNullOrEmpty(cfg.Token) && !string.IsNullOrEmpty(tokEnv))
            {
                string envVal = Environment.GetEnvironmentVariable(tokEnv);
                if (!string.IsNullOrEmpty(envVal)) cfg.Token = envVal.Trim();
            }

            cfg.TimeoutSec = GetIntField(data, "timeout_sec", cfg.TimeoutSec);
            string dbg = GetStringField(data, "debug_log");
            if (!string.IsNullOrEmpty(dbg)) cfg.DebugLog = dbg;
            cfg.ConfigSource = path;
        }

        private static string CompactJsonLine(string raw)
        {
            StringBuilder sb = new StringBuilder(raw.Length);
            bool inString = false;
            bool escaped = false;
            for (int i = 0; i < raw.Length; i++)
            {
                char c = raw[i];
                if (inString)
                {
                    if (escaped)
                    {
                        sb.Append(c);
                        escaped = false;
                    }
                    else if (c == '\\')
                    {
                        sb.Append(c);
                        escaped = true;
                    }
                    else if (c == '"')
                    {
                        sb.Append(c);
                        inString = false;
                    }
                    else if (c == '\r')
                    {
                        sb.Append("\\r");
                    }
                    else if (c == '\n')
                    {
                        sb.Append("\\n");
                    }
                    else
                    {
                        sb.Append(c);
                    }
                }
                else
                {
                    if (c == '"')
                    {
                        inString = true;
                        sb.Append(c);
                    }
                    else if (c == '\r' || c == '\n')
                    {
                        continue;
                    }
                    else
                    {
                        sb.Append(c);
                    }
                }
            }
            return sb.ToString().Trim();
        }

        private static List<string> ExtractSsePayloads(string sseBody)
        {
            List<string> payloads = new List<string>();
            StringBuilder current = new StringBuilder();
            using (StringReader sr = new StringReader(sseBody))
            {
                string line;
                while ((line = sr.ReadLine()) != null)
                {
                    if (line.Length == 0)
                    {
                        if (current.Length > 0)
                        {
                            string item = CompactJsonLine(current.ToString());
                            if (!string.IsNullOrEmpty(item))
                            {
                                payloads.Add(item);
                            }
                            current.Length = 0;
                        }
                        continue;
                    }
                    if (line.StartsWith("data:", StringComparison.OrdinalIgnoreCase))
                    {
                        string part = line.Substring(5);
                        if (part.StartsWith(" "))
                        {
                            part = part.Substring(1);
                        }
                        if (current.Length > 0)
                        {
                            current.Append('\n');
                        }
                        current.Append(part);
                    }
                }
            }
            if (current.Length > 0)
            {
                string tail = CompactJsonLine(current.ToString());
                if (!string.IsNullOrEmpty(tail))
                {
                    payloads.Add(tail);
                }
            }
            return payloads;
        }

        private static HttpForwardResult PostOnce(string targetUrl, string payloadJson, BridgeConfig cfg)
        {
            HttpWebRequest req = (HttpWebRequest)WebRequest.Create(targetUrl);
            req.Method = "POST";
            // CRITICAL: Bypass Windows system proxy / Clash / v2rayN so VPN/LAN/localhost routes never get hijacked
            req.Proxy = null;
            req.Timeout = cfg.TimeoutSec * 1000;
            req.ReadWriteTimeout = cfg.TimeoutSec * 1000;
            req.ContentType = "application/json; charset=utf-8";
            req.Accept = "application/json, text/event-stream";
            req.UserAgent = "CanonBase-Bridge-Win/1.1";
            if (!string.IsNullOrEmpty(cfg.Token))
            {
                req.Headers["Authorization"] = "Bearer " + cfg.Token;
            }
            if (!string.IsNullOrEmpty(_sessionId))
            {
                req.Headers["Mcp-Session-Id"] = _sessionId;
            }

            byte[] reqBytes = Utf8NoBom.GetBytes(payloadJson);
            req.ContentLength = reqBytes.Length;
            using (Stream reqStream = req.GetRequestStream())
            {
                reqStream.Write(reqBytes, 0, reqBytes.Length);
            }

            using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
            {
                HttpForwardResult res = new HttpForwardResult();
                res.StatusCode = (int)resp.StatusCode;
                res.ContentType = resp.ContentType ?? "";
                res.SessionId = resp.Headers["Mcp-Session-Id"] ?? "";
                using (Stream respStream = resp.GetResponseStream())
                {
                    if (respStream != null)
                    {
                        using (StreamReader reader = new StreamReader(respStream, Utf8NoBom))
                        {
                            res.Body = reader.ReadToEnd();
                        }
                    }
                    else
                    {
                        res.Body = "";
                    }
                }
                return res;
            }
        }

        private static HttpForwardResult PostWithFallback(string payloadJson, BridgeConfig cfg)
        {
            try
            {
                return PostOnce(cfg.Url, payloadJson, cfg);
            }
            catch (WebException ex)
            {
                // Only fail over on transport/connection failure (no HTTP response), NOT on 401/403/404 auth errors
                if (ex.Response == null && !string.IsNullOrEmpty(cfg.FallbackUrl))
                {
                    DebugLog(string.Format("Primary endpoint failed ({0}); failing over to fallback_url", ex.Status));
                    return PostOnce(cfg.FallbackUrl, payloadJson, cfg);
                }
                throw;
            }
        }

        private static string BuildJsonRpcError(object idValue, int code, string message)
        {
            JavaScriptSerializer ser = CreateSerializer();
            Dictionary<string, object> errObj = new Dictionary<string, object>();
            errObj["code"] = code;
            errObj["message"] = message;
            Dictionary<string, object> envelope = new Dictionary<string, object>();
            envelope["jsonrpc"] = "2.0";
            envelope["id"] = idValue;
            envelope["error"] = errObj;
            return ser.Serialize(envelope);
        }

        private static string MaskToken(string token)
        {
            if (string.IsNullOrEmpty(token))
            {
                return "(none / capability-url mode)";
            }
            if (token.Length <= 8)
            {
                return "***";
            }
            return token.Substring(0, 4) + "..." + token.Substring(token.Length - 4);
        }

        private static string RedactUrl(string url)
        {
            if (string.IsNullOrEmpty(url))
            {
                return "";
            }
            int idx = url.IndexOf("/cap/", StringComparison.OrdinalIgnoreCase);
            if (idx >= 0)
            {
                return url.Substring(0, idx + 5) + "***";
            }
            return url;
        }

        private static string FormatWebException(WebException ex)
        {
            HttpWebResponse httpResp = ex.Response as HttpWebResponse;
            if (httpResp != null)
            {
                int code = (int)httpResp.StatusCode;
                string body = "";
                try
                {
                    using (Stream s = httpResp.GetResponseStream())
                    {
                        if (s != null)
                        {
                            using (StreamReader sr = new StreamReader(s, Utf8NoBom))
                            {
                                body = sr.ReadToEnd();
                            }
                        }
                    }
                }
                catch
                {
                    body = "";
                }
                if (body.Length > 300)
                {
                    body = body.Substring(0, 300) + "...";
                }
                return string.Format("HTTP {0} ({1}): {2}", code, httpResp.StatusDescription, body);
            }
            return string.Format("Network error ({0}): {1}", ex.Status, ex.Message);
        }

        private static List<string> ExtractMessagesFromHttp(HttpForwardResult res)
        {
            List<string> msgs = new List<string>();
            if (!string.IsNullOrEmpty(res.SessionId))
            {
                _sessionId = res.SessionId;
            }
            if (res.StatusCode == 202 || res.StatusCode == 204 || string.IsNullOrWhiteSpace(res.Body))
            {
                return msgs;
            }
            if (res.ContentType.IndexOf("text/event-stream", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return ExtractSsePayloads(res.Body);
            }
            string compact = CompactJsonLine(res.Body);
            if (!string.IsNullOrEmpty(compact))
            {
                msgs.Add(compact);
            }
            return msgs;
        }

        private static int RunSelfTest(BridgeConfig cfg)
        {
            Console.WriteLine("Config source : " + cfg.ConfigSource);
            Console.WriteLine("Primary URL   : " + RedactUrl(cfg.Url));
            if (!string.IsNullOrEmpty(cfg.FallbackUrl))
            {
                Console.WriteLine("Fallback URL  : " + RedactUrl(cfg.FallbackUrl));
            }
            Console.WriteLine("Auth token    : " + MaskToken(cfg.Token));
            Console.WriteLine("Proxy bypass  : enabled (direct connection, immune to Clash/system proxy)");
            Console.WriteLine();

            try
            {
                string initReq =
                    "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{" +
                    "\"protocolVersion\":\"2025-03-26\",\"capabilities\":{}," +
                    "\"clientInfo\":{\"name\":\"canonbase-bridge-selftest\",\"version\":\"1.1.0\"}}}";
                HttpForwardResult initRes = PostWithFallback(initReq, cfg);
                List<string> initMsgs = ExtractMessagesFromHttp(initRes);
                if (initMsgs.Count == 0)
                {
                    Console.WriteLine("[FAIL] Empty response to initialize (HTTP " + initRes.StatusCode + ")");
                    return 1;
                }
                Console.WriteLine("[OK] Step 1/2 initialize succeeded (HTTP " + initRes.StatusCode + ")");

                string listReq = "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\",\"params\":{}}";
                HttpForwardResult listRes = PostWithFallback(listReq, cfg);
                List<string> listMsgs = ExtractMessagesFromHttp(listRes);
                if (listMsgs.Count == 0)
                {
                    Console.WriteLine("[FAIL] Empty response to tools/list (HTTP " + listRes.StatusCode + ")");
                    return 1;
                }

                JavaScriptSerializer ser = CreateSerializer();
                Dictionary<string, object> parsed = ser.Deserialize<Dictionary<string, object>>(listMsgs[0]);
                List<string> toolNames = new List<string>();
                if (parsed != null && parsed.ContainsKey("result"))
                {
                    Dictionary<string, object> resultObj = parsed["result"] as Dictionary<string, object>;
                    if (resultObj != null && resultObj.ContainsKey("tools"))
                    {
                        ArrayList arr = resultObj["tools"] as ArrayList;
                        if (arr != null)
                        {
                            for (int i = 0; i < arr.Count; i++)
                            {
                                Dictionary<string, object> tObj = arr[i] as Dictionary<string, object>;
                                if (tObj != null && tObj.ContainsKey("name") && tObj["name"] != null)
                                {
                                    toolNames.Add(tObj["name"].ToString());
                                }
                            }
                        }
                    }
                }
                Console.WriteLine(
                    string.Format("[OK] Step 2/2 tools/list succeeded! Visible tools ({0}): {1}",
                        toolNames.Count, string.Join(", ", toolNames.ToArray()))
                );
                Console.WriteLine();
                Console.WriteLine("[PASS] CanonBase MCP Bridge is ready for WorkBuddy / Codex / Antigravity.");
                return 0;
            }
            catch (WebException ex)
            {
                Console.WriteLine("[FAIL] " + FormatWebException(ex));
                Console.WriteLine("Hint : Check WireGuard tunnel status, URL, and token validity.");
                return 1;
            }
            catch (Exception ex)
            {
                Console.WriteLine("[FAIL] " + ex.Message);
                return 1;
            }
        }

        private static int RunStdioLoop(BridgeConfig cfg)
        {
            DebugLog(string.Format("Bridge started; url={0}, timeout={1}s", RedactUrl(cfg.Url), cfg.TimeoutSec));
            JavaScriptSerializer ser = CreateSerializer();

            using (StreamReader stdin = new StreamReader(Console.OpenStandardInput(), Utf8NoBom))
            using (StreamWriter stdout = new StreamWriter(Console.OpenStandardOutput(), Utf8NoBom))
            {
                stdout.AutoFlush = true;
                string line;
                while ((line = stdin.ReadLine()) != null)
                {
                    string trimmed = line.Trim();
                    if (trimmed.Length == 0)
                    {
                        continue;
                    }

                    bool hasId = false;
                    object reqId = null;
                    string method = "";
                    try
                    {
                        Dictionary<string, object> parsed = ser.Deserialize<Dictionary<string, object>>(trimmed);
                        if (parsed != null)
                        {
                            if (parsed.ContainsKey("id"))
                            {
                                hasId = true;
                                reqId = parsed["id"];
                            }
                            if (parsed.ContainsKey("method") && parsed["method"] != null)
                            {
                                method = parsed["method"].ToString();
                            }
                        }
                    }
                    catch
                    {
                        // Forward raw payload even if not a plain object
                    }

                    DebugLog(string.Format("-> method={0} hasId={1} bytes={2}", method, hasId, trimmed.Length));

                    try
                    {
                        HttpForwardResult res = PostWithFallback(trimmed, cfg);
                        List<string> outMsgs = ExtractMessagesFromHttp(res);
                        DebugLog(string.Format("<- HTTP {0} messages={1}", res.StatusCode, outMsgs.Count));
                        for (int i = 0; i < outMsgs.Count; i++)
                        {
                            stdout.WriteLine(outMsgs[i]);
                        }
                    }
                    catch (WebException ex)
                    {
                        string detail = FormatWebException(ex);
                        DebugLog("<- ERROR " + detail);
                        if (hasId)
                        {
                            stdout.WriteLine(BuildJsonRpcError(reqId, -32000, detail));
                        }
                    }
                    catch (Exception ex)
                    {
                        DebugLog("<- EXCEPTION " + ex.Message);
                        if (hasId)
                        {
                            stdout.WriteLine(BuildJsonRpcError(reqId, -32000, ex.Message));
                        }
                    }
                }
            }
            DebugLog("Bridge exited cleanly on stdin EOF.");
            return 0;
        }

        public static int Main(string[] args)
        {
            Console.InputEncoding = Utf8NoBom;
            Console.OutputEncoding = Utf8NoBom;
            ConfigureTlsAndHttp();

            BridgeConfig cfg = new BridgeConfig();
            string explicitConfigPath = null;
            string cliUrl = null;
            string cliFallbackUrl = null;
            string cliToken = null;
            string cliTokenEnv = null;
            string cliDebugLog = null;
            int cliTimeout = 0;
            bool selfTest = false;

            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a == "--help" || a == "-h")
                {
                    PrintUsage();
                    return 0;
                }
                else if (a == "--self-test")
                {
                    selfTest = true;
                }
                else if (a == "--config" && i + 1 < args.Length)
                {
                    explicitConfigPath = args[++i];
                }
                else if (a == "--url" && i + 1 < args.Length)
                {
                    cliUrl = args[++i];
                }
                else if (a == "--fallback-url" && i + 1 < args.Length)
                {
                    cliFallbackUrl = args[++i];
                }
                else if (a == "--token" && i + 1 < args.Length)
                {
                    cliToken = args[++i];
                }
                else if (a == "--token-env" && i + 1 < args.Length)
                {
                    cliTokenEnv = args[++i];
                }
                else if (a == "--timeout" && i + 1 < args.Length)
                {
                    int.TryParse(args[++i], out cliTimeout);
                }
                else if (a == "--debug-log" && i + 1 < args.Length)
                {
                    cliDebugLog = args[++i];
                }
            }

            try
            {
                if (!string.IsNullOrEmpty(explicitConfigPath))
                {
                    if (!File.Exists(explicitConfigPath))
                    {
                        Console.Error.WriteLine("[ERROR] Config file not found: " + explicitConfigPath);
                        return 2;
                    }
                    LoadConfigFile(explicitConfigPath, cfg);
                }
                else
                {
                    string sibling = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "canonbase-bridge.json");
                    if (File.Exists(sibling))
                    {
                        LoadConfigFile(sibling, cfg);
                    }
                }
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine("[ERROR] Failed to read config JSON: " + ex.Message);
                return 2;
            }

            // Environment fallback
            if (string.IsNullOrEmpty(cfg.Url))
            {
                string envUrl = Environment.GetEnvironmentVariable("CANONBASE_URL");
                if (!string.IsNullOrEmpty(envUrl)) cfg.Url = envUrl.Trim();
            }
            if (string.IsNullOrEmpty(cfg.FallbackUrl))
            {
                string envFb = Environment.GetEnvironmentVariable("CANONBASE_FALLBACK_URL");
                if (!string.IsNullOrEmpty(envFb)) cfg.FallbackUrl = envFb.Trim();
            }
            if (string.IsNullOrEmpty(cfg.Token))
            {
                string envTokName = !string.IsNullOrEmpty(cliTokenEnv) ? cliTokenEnv : "CANONBASE_TOKEN";
                string envTok = Environment.GetEnvironmentVariable(envTokName);
                if (!string.IsNullOrEmpty(envTok)) cfg.Token = envTok.Trim();
            }

            // Explicit CLI overrides
            if (!string.IsNullOrEmpty(cliUrl)) cfg.Url = cliUrl.Trim();
            if (!string.IsNullOrEmpty(cliFallbackUrl)) cfg.FallbackUrl = cliFallbackUrl.Trim();
            if (!string.IsNullOrEmpty(cliTokenEnv))
            {
                string envTok = Environment.GetEnvironmentVariable(cliTokenEnv);
                if (!string.IsNullOrEmpty(envTok)) cfg.Token = envTok.Trim();
            }
            if (!string.IsNullOrEmpty(cliToken)) cfg.Token = cliToken.Trim();
            if (cliTimeout > 0) cfg.TimeoutSec = cliTimeout;
            if (!string.IsNullOrEmpty(cliDebugLog)) cfg.DebugLog = cliDebugLog.Trim();

            _debugLogPath = cfg.DebugLog;

            if (string.IsNullOrEmpty(cfg.Url))
            {
                Console.Error.WriteLine("[ERROR] Missing target MCP URL. Provide sibling canonbase-bridge.json or --url.");
                return 2;
            }

            return selfTest ? RunSelfTest(cfg) : RunStdioLoop(cfg);
        }
    }
}
