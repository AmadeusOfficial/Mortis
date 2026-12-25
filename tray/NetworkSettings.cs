using System.Globalization;
using System.Net;
using System.Net.Http;
using System.Text;

namespace Mortis.Tray;

// 检查更新走的线路顺序：先项目配置的代理（如果配了），再系统代理，最后直连。
internal enum UpdateRoute
{
    ConfiguredProxy,
    SystemProxy,
    Direct,
}

// 从数据目录的 config.toml、secrets.toml 读取 [network] 段。
// 只读托盘更新需要的几个键，文件缺失或解析失败时按没有配置代理处理。
internal sealed record NetworkSettings(
    string Host,
    int Port,
    string Username,
    string Password,
    bool IgnoreCertErrors)
{
    internal const int DefaultPort = 7890;
    private const string NetworkSection = "network";

    internal static NetworkSettings Load(string dataDir)
    {
        const string RootSection = "";
        var configPath = Path.Combine(dataDir, "config.toml");
        var secretsPath = Path.Combine(dataDir, "secrets.toml");
        var config = TomlSection.Read(configPath, NetworkSection);
        var rootConfig = TomlSection.Read(configPath, RootSection);
        var secrets = TomlSection.Read(secretsPath, NetworkSection);
        var rootSecrets = TomlSection.Read(secretsPath, RootSection);

        var host = Value(config, rootConfig, "proxy_host").Trim();
        var port = DefaultPort;
        if (int.TryParse(Value(config, rootConfig, "proxy_port").Trim(), NumberStyles.None, CultureInfo.InvariantCulture, out var parsed)
            && parsed is >= 1 and <= 65535)
        {
            port = parsed;
        }

        var ignore = string.Equals(Value(config, rootConfig, "ignore_cert_errors").Trim(), "true", StringComparison.OrdinalIgnoreCase);
        return new NetworkSettings(
            host,
            port,
            Value(secrets, rootSecrets, "proxy_username"),
            Value(secrets, rootSecrets, "proxy_password"),
            ignore);
    }

    private static string Value(Dictionary<string, string> section, Dictionary<string, string> root, string key)
    {
        if (section.TryGetValue(key, out var value))
        {
            return value;
        }

        return root.TryGetValue(key, out var old) ? old : string.Empty;
    }

    private Uri? ConfiguredProxyUri()
    {
        if (Host.Length == 0)
        {
            return null;
        }

        var host = Host.Contains(':') && !Host.StartsWith('[') ? $"[{Host}]" : Host;
        return Uri.TryCreate($"http://{host}:{Port}/", UriKind.Absolute, out var uri)
            && string.Equals(uri.Scheme, Uri.UriSchemeHttp, StringComparison.OrdinalIgnoreCase)
            ? uri
            : null;
    }

    internal bool HasConfiguredProxy => ConfiguredProxyUri() is not null;

    // 按“配置代理 → 系统代理 → 直连”的顺序，从指定线路开始生成回退列表。
    internal IReadOnlyList<UpdateRoute> FallbackRoutes(UpdateRoute first)
    {
        var routes = new List<UpdateRoute>();
        if (HasConfiguredProxy)
        {
            routes.Add(UpdateRoute.ConfiguredProxy);
        }

        routes.Add(UpdateRoute.SystemProxy);
        routes.Add(UpdateRoute.Direct);

        var start = routes.IndexOf(first);
        return start <= 0 ? routes : routes[start..];
    }

    internal HttpClient CreateClient(UpdateRoute route, TimeSpan timeout, bool allowAutoRedirect, string userAgent)
    {
        var handler = new HttpClientHandler
        {
            AllowAutoRedirect = allowAutoRedirect,
            UseProxy = route != UpdateRoute.Direct,
        };

        if (route == UpdateRoute.ConfiguredProxy)
        {
            var uri = ConfiguredProxyUri()
                ?? throw new InvalidOperationException("配置的代理地址无效。");
            var proxy = new WebProxy(uri);
            if (Username.Length > 0)
            {
                proxy.Credentials = new NetworkCredential(Username, Password);
            }

            handler.Proxy = proxy;
            handler.UseProxy = true;
        }

        if (IgnoreCertErrors)
        {
            handler.ServerCertificateCustomValidationCallback =
                HttpClientHandler.DangerousAcceptAnyServerCertificateValidator;
        }

        var client = new HttpClient(handler) { Timeout = timeout };
        client.DefaultRequestHeaders.UserAgent.ParseAdd(userAgent);
        return client;
    }
}

// 一次检查更新用到的客户端集合，用完即可释放，方便配置改动后下次检查生效。
internal sealed class UpdateCheckClients : IDisposable
{
    private readonly List<HttpClient> _owned = [];
    internal IReadOnlyList<(HttpClient Client, UpdateRoute Route)> Entries { get; }

    internal UpdateCheckClients(NetworkSettings settings, string userAgent, TimeSpan timeout)
    {
        var entries = new List<(HttpClient Client, UpdateRoute Route)>();
        void Add(UpdateRoute route)
        {
            var client = settings.CreateClient(route, timeout, allowAutoRedirect: false, userAgent);
            _owned.Add(client);
            entries.Add((client, route));
        }

        if (settings.HasConfiguredProxy)
        {
            Add(UpdateRoute.ConfiguredProxy);
        }

        Add(UpdateRoute.SystemProxy);
        Add(UpdateRoute.Direct);
        Entries = entries;
    }

    public void Dispose()
    {
        foreach (var client in _owned)
        {
            client.Dispose();
        }
    }
}

internal static class TomlSection
{
    // 只取一个节里的键值，足够读取 [network]；不是完整的 TOML 解析器。
    internal static Dictionary<string, string> Read(string path, string section)
    {
        var result = new Dictionary<string, string>(StringComparer.Ordinal);
        string[] lines;
        try
        {
            lines = File.ReadAllLines(path, Encoding.UTF8);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or NotSupportedException)
        {
            return result;
        }

        var current = string.Empty;
        foreach (var raw in lines)
        {
            var line = raw.Trim();
            if (line.Length == 0 || line[0] == '#')
            {
                continue;
            }

            if (line[0] == '[')
            {
                if (line.StartsWith("[[", StringComparison.Ordinal))
                {
                    current = string.Empty;
                    continue;
                }

                var end = line.IndexOf(']');
                current = end > 1 ? line[1..end].Trim() : string.Empty;
                continue;
            }

            if (!string.Equals(current, section, StringComparison.Ordinal))
            {
                continue;
            }

            var equals = line.IndexOf('=');
            if (equals <= 0)
            {
                continue;
            }

            var key = line[..equals].Trim().Trim('"');
            var value = StripComment(line[(equals + 1)..]).Trim();
            result[key] = ParseValue(value);
        }

        return result;
    }

    private static string StripComment(string text)
    {
        var quote = '\0';
        var escaped = false;
        for (var i = 0; i < text.Length; i++)
        {
            var c = text[i];
            if (quote != '\0')
            {
                if (quote == '"' && escaped)
                {
                    escaped = false;
                }
                else if (quote == '"' && c == '\\')
                {
                    escaped = true;
                }
                else if (c == quote)
                {
                    quote = '\0';
                }

                continue;
            }

            if (c is '"' or '\'')
            {
                quote = c;
            }
            else if (c == '#')
            {
                return text[..i];
            }
        }

        return text;
    }

    private static string ParseValue(string raw)
    {
        if (raw.StartsWith('"'))
        {
            return ParseBasicString(raw);
        }

        if (raw.StartsWith('\''))
        {
            var end = raw.IndexOf('\'', 1);
            return end > 0 ? raw[1..end] : raw[1..];
        }

        return raw;
    }

    private static string ParseBasicString(string raw)
    {
        var text = new StringBuilder();
        for (var i = 1; i < raw.Length; i++)
        {
            var c = raw[i];
            if (c == '"')
            {
                break;
            }

            if (c != '\\' || i + 1 >= raw.Length)
            {
                text.Append(c);
                continue;
            }

            var escape = raw[++i];
            switch (escape)
            {
                case '"': text.Append('"'); break;
                case '\\': text.Append('\\'); break;
                case 'b': text.Append('\b'); break;
                case 't': text.Append('\t'); break;
                case 'n': text.Append('\n'); break;
                case 'f': text.Append('\f'); break;
                case 'r': text.Append('\r'); break;
                case 'u':
                    if (TryHex(raw, i + 1, 4, out var code) && code <= 0xFFFF)
                    {
                        text.Append((char)code);
                        i += 4;
                    }
                    else
                    {
                        text.Append('u');
                    }

                    break;
                case 'U':
                    if (TryHex(raw, i + 1, 8, out var codePoint) && codePoint <= 0x10FFFF)
                    {
                        text.Append(char.ConvertFromUtf32(codePoint));
                        i += 8;
                    }
                    else
                    {
                        text.Append('U');
                    }

                    break;
                default: text.Append(escape); break;
            }
        }

        return text.ToString();
    }

    private static bool TryHex(string text, int start, int length, out int value)
    {
        value = 0;
        if (start + length > text.Length)
        {
            return false;
        }

        return int.TryParse(text.AsSpan(start, length), NumberStyles.HexNumber, CultureInfo.InvariantCulture, out value);
    }
}