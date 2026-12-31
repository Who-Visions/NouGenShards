/**
 * Secret redaction. (TS mimic of brain_scan/redaction.py)
 *
 * Each pattern is kept byte-for-byte equivalent to the Python `re.compile` source.
 * Python's inline `(?i)` on the final general-secret regex is unsupported mid-pattern
 * in JS, so the `i` flag is applied to that whole RegExp; every other pattern stays
 * case-sensitive exactly as written. All patterns use the global flag so `.sub`/
 * `.replace` redacts every occurrence (mirroring Python's `pattern.sub`).
 */

export const SECRET_PATTERNS: [RegExp, string][] = [
  // Specific Providers (MUST be before generic to match specific tags)
  [/sk-ant-[a-zA-Z0-9_-]{20,}/g, "<REDACTED_ANTHROPIC_KEY>"],
  [/sk-or-v1-[a-zA-Z0-9_-]{20,}/g, "<REDACTED_OPENROUTER_KEY>"],
  // OpenAI: project/service-account keys plus classic; allow _ and - so modern
  // sk-proj-/sk-svcacct- keys redact in full, not just up to the first dash.
  [/sk-(?:proj|svcacct|admin)-[a-zA-Z0-9_-]{20,}/g, "<REDACTED_OPENAI_KEY>"],
  [/sk-[a-zA-Z0-9_-]{20,}/g, "<REDACTED_OPENAI_KEY>"],
  [/hf_[a-zA-Z0-9_-]{20,}/g, "<REDACTED_HF_KEY>"],
  [/gh[pousr]_[A-Za-z0-9]{20,}/g, "<REDACTED_GITHUB_TOKEN>"],
  [/github_pat_[A-Za-z0-9_]{20,}/g, "<REDACTED_GITHUB_TOKEN>"],
  // AWS: AKIA (long-term) and ASIA (STS temporary) keys.
  [/(?:AKIA|ASIA)[0-9A-Z]{16}/g, "<REDACTED_AWS_ACCESS_KEY>"],
  [/AIza[0-9A-Za-z_-]{30,}/g, "<REDACTED_GOOGLE_KEY>"],
  [/ya29\.[0-9A-Za-z_-]{20,}/g, "<REDACTED_GOOGLE_OAUTH_TOKEN>"],
  [/AQ\.[0-9A-Za-z_-]{24,}/g, "<REDACTED_GOOGLE_AQ_TOKEN>"],
  [/1\/\/0[0-9A-Za-z_-]{30,}/g, "<REDACTED_GOOGLE_REFRESH_TOKEN>"],
  [/\bref-[0-9a-f]{20,}\b/g, "<REDACTED_REF_KEY>"],
  [/xox[baprs]-[A-Za-z0-9-]{10,}/g, "<REDACTED_SLACK_TOKEN>"],
  // Match the token itself; do not consume a leading delimiter (that corrupted
  // surrounding JSON and missed adjacent tokens).
  [/nougen_[a-z]+_token_[A-Za-z0-9]+/g, "<REDACTED_NOUGEN_TOKEN>"],
  [
    /-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]+?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----/g,
    "<REDACTED_PRIVATE_KEY>",
  ],
  // Truncated private key (no END marker, common in clipped logs). Runs after
  // the complete-key pattern above.
  [/-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]+/g, "<REDACTED_PRIVATE_KEY>"],

  // Database / broker URLs with embedded credentials. Optional +driver suffix
  // (SQLAlchemy form) and optional path so bare host:port URLs still redact.
  [
    /(postgres|postgresql|mysql|mariadb|mongodb|redis|rediss|amqp|amqps)(?:\+[a-z0-9]+)?:\/\/[^:\s/"']+:[^@\s/"']+@[^\s/"']+(?:\/[^\s"']*)?/g,
    "<REDACTED_DB_URL>",
  ],

  // JWTs (trailing segment may be empty for unsigned/alg=none tokens).
  [/eyJ[a-zA-Z0-9_-]+\.eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]*/g, "<REDACTED_JWT>"],

  // --- added 2026-09-07 from the cross-node shape audit, mirroring the eight
  // additions on the Python side. This table and redaction.py are two halves
  // of one set with no parity test between them, which is the same drift that
  // let three nodes each miss half the shapes -- one layer down. Keep them
  // byte-equivalent; tests/test_credential_patterns.py::test_typescript_half_
  // has_parity is the guard.
  // Marker-only, zero-entropy shapes -- see the Python half.
  [/-----END[ A-Z0-9]*PRIVATE KEY-----/g, "<REDACTED_PRIVATE_KEY>"],
  [/DefaultEndpointsProtocol\s*=\s*[a-z]+;[^\s]*/g, "<REDACTED_AZURE_CONNECTION>"],
  [/sk_live_[A-Za-z0-9]{16,}/g, "<REDACTED_STRIPE_KEY>"],
  [/sk_test_[A-Za-z0-9]{16,}/g, "<REDACTED_STRIPE_KEY>"],
  [/glpat-[A-Za-z0-9_\-]{20,}(?:\.[A-Za-z0-9_\-]{2,})*/g, "<REDACTED_GITLAB_TOKEN>"],
  [/npm_[A-Za-z0-9]{36}/g, "<REDACTED_NPM_TOKEN>"],
  [/v1\.0-[A-Za-z0-9]{20,}-[A-Za-z0-9_\-]{20,}/g, "<REDACTED_CLOUDFLARE_TOKEN>"],
  [/(AccountKey\s*=\s*)[A-Za-z0-9+/=]{20,}/gi, "$1<REDACTED_AZURE_KEY>"],
  // A PEM header with no body after it -- a truncated log line.
  [/-----BEGIN[ A-Z0-9]*PRIVATE KEY-----/g, "<REDACTED_PRIVATE_KEY>"],

  // A credential name as a quoted key: JSON, Python dicts. The closing quote after
  // the name stops both label rules below. The value runs to its own closing quote,
  // or to the end of the line when the text was cut off. Links, $VARIABLE references
  // and values a provider rule already replaced are left as they are. So are
  // names about a token rather than holding one (token_usage, token_url, "tokens").
  [
    /((["'])[^"'\\\s]{0,64}(?:TOKEN|(?:SECRET(?:[_-]?KEY)?|PASSWORD|PASSWD|CREDENTIAL|(?:API|PRIVATE|ACCESS)[_-]?KEY)s?)(?![A-Za-z]|(?:[_-]?KEY)?[_-](?:name|type|count|usage|measurement|budget|limit|unit|url|uri|path|file)(?![A-Za-z]))[^"'\\\s]{0,64}\2\s*:\s*(["']))(?!https?:\/\/|(?:\$\{?(?:env:)?[A-Za-z_][\w.]*\}?|<REDACTED_[A-Z_]+>)\3)(?:(?:\\(?:\\|\3|[^\\\n])|(?!\3)[^\\\n])){8,}/gi,
    "$1<REDACTED_SECRET>",
  ],
  // The same, for JSON stored inside a JSON string (quotes carry backslashes).
  [
    /(?<!\\)((\\{1,64})(["'])[^"'\\\s]{0,64}(?:TOKEN|(?:SECRET(?:[_-]?KEY)?|PASSWORD|PASSWD|CREDENTIAL|(?:API|PRIVATE|ACCESS)[_-]?KEY)s?)(?![A-Za-z]|(?:[_-]?KEY)?[_-](?:name|type|count|usage|measurement|budget|limit|unit|url|uri|path|file)(?![A-Za-z]))[^"'\\\s]{0,64}\2\3\s*:\s*\2\3)(?!https?:\/\/|(?:\$\{?(?:env:)?[A-Za-z_][\w.]*\}?|<REDACTED_[A-Z_]+>)\2\3)(?:(?:\2\\(?:\2\\|\2\3|[^\\\n])|(?!\3)[^\\\n])){8,}/gi,
    "$1<REDACTED_SECRET>",
  ],
  // NAME="value" with any symbol in it, the quotes escaped or not.
  [
    /((?<![A-Za-z0-9_])[A-Za-z0-9_-]{0,64}(?:SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|(?:API|PRIVATE|ACCESS)[_-]?KEY)(?!(?:[_-]?KEY)?[_-](?:name|type|count|usage|measurement|budget|limit|unit|url|uri|path|file)(?![A-Za-z]))[A-Za-z0-9_]{0,64}\s*[=:]\s*(\\{0,64})")(?!https?:\/\/|(?:\$\{?(?:env:)?[A-Za-z_][\w.]*\}?|<REDACTED_[A-Z_]+>)\2")(?!\s|[,\]}]\s*(?:\\*["']|[\[{]|-?\d[\d.eE+-]*\s*[,\]}]|(?:true|false|null)\b|$))(?:(?:(?:\2\\(?:\2\\|\2"|[^\\\n])|(?!")[^\\\n])){8,}(?=\2")|(?:(?:\2\\(?:\2\\|\2"|[^\\\n\s])|(?!")[^\\\n\s])){8,})/gi,
    "$1<REDACTED_SECRET>",
  ],
  // Single quotes apart, because an apostrophe in prose must not run past the end
  // of the JSON string it sits in.
  [
    /((?<![A-Za-z0-9_])[A-Za-z0-9_-]{0,64}(?:SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|(?:API|PRIVATE|ACCESS)[_-]?KEY)(?!(?:[_-]?KEY)?[_-](?:name|type|count|usage|measurement|budget|limit|unit|url|uri|path|file)(?![A-Za-z]))[A-Za-z0-9_]{0,64}\s*[=:]\s*(\\{0,64})')(?!https?:\/\/|(?:\$\{?(?:env:)?[A-Za-z_][\w.]*\}?|<REDACTED_[A-Z_]+>)\2')(?!\s|[,\]}]\s*(?:\\*["']|[\[{]|-?\d[\d.eE+-]*\s*[,\]}]|(?:true|false|null)\b|$))(?:(?:(?!\\*"\s*[,:}\]])(?:\2\\(?:\2\\|\2'|[^\\\n])|(?!')[^\\\n])){8,}(?=\2')|(?:(?!\\*"\s*[,:}\]])(?:\2\\(?:\2\\|\2'|[^\\\n\s])|(?!')[^\\\n\s])){8,})/gi,
    "$1<REDACTED_SECRET>",
  ],
  // NAME=value with symbols. Without this only the part before the first symbol went.
  // Stops at brackets, separators and the next URL parameter. Name lengths are
  // capped here so a long run of label words cannot make matching slow.
  [
    /((?<![A-Za-z0-9_])[A-Za-z0-9_-]{0,64}(?:SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|(?:API|PRIVATE|ACCESS)[_-]?KEY)(?!(?:[_-]?KEY)?[_-](?:name|type|count|usage|measurement|budget|limit|unit|url|uri|path|file)(?![A-Za-z]))[A-Za-z0-9_]{0,64}\s*[=:]\s*)(?!https?:\/\/|\$\{?(?:env:)?[A-Za-z_][\w.]*\}?(?=[,;|]*(?:[\s"'`()\[\]{}<>\\]|$)|[,;|][\w.-]{1,64}(?:=|:\s))|\*\*[\w-]+\*\*(?=[,;|]*(?:[\s"'`()\[\]{}<>\\]|$)|[,;|][\w.-]{1,64}(?:=|:\s)))(?:[^\s"'`()\[\]{}<>\\,;|&:]|\\(?![\\"'nrt]|$)|&(?![\w.%$\[\]-]+=)|[,;|:](?=[,;|:]{0,16}[^\s"'`()\[\]{}<>,;|:])(?![,;|]{0,16}[\w.-]{1,64}(?:=|:\s))){8,}/gi,
    "$1<REDACTED_SECRET>",
  ],

  // Runs BEFORE the generic label rule below: that rule matches a bare label
  // anywhere, so NGS_NODE_TOKEN=<value> became NGS_NODE_<REDACTED_SECRET>,
  // destroying half the key's own NAME.
  [
    /([A-Za-z0-9]*(?:SECRET|TOKEN|PASSWORD|PASSWD|APIKEY|API_KEY|PRIVATE_KEY|ACCESS_KEY|CREDENTIAL)[A-Za-z0-9_]*\s*[=:]\s*)['"]?[A-Za-z0-9_\-+/=.~]{8,}/gi,
    "$1<REDACTED_SECRET>",
  ],

  // General API Keys / Tokens. Broadened value charset for base64/url-safe
  // secrets (+/=.~) and added labels (bearer/client_secret/pwd/pat/...).
  [
    /(?:api[_-]?key|secret|token|password|passwd|pwd|auth|credential|access[_-]?key|client[_-]?secret|private[_-]?key|bearer|session[_-]?token|\bpat\b|\bkey\b)[\s:=]+['"]?([A-Za-z0-9_\-+/=.~]{16,})['"]?/gi,
    "<REDACTED_SECRET>",
  ],
];

/** Scans and redacts known secret patterns from content. */
export function redact_content(content: string): string {
  if (!content) {
    return content;
  }

  let redacted = content;
  for (const [pattern, replacement] of SECRET_PATTERNS) {
    redacted = redacted.replace(pattern, replacement);
  }
  return redacted;
}
