"""Browser-facing projections of observable model activity and provider-reported usage."""
import json
import re
from itertools import groupby

USAGE_KEYS = ("input", "output", "reportedRounds", "requests", "cachedInput", "cacheReportedInput", "cacheReports")


def usage_snapshot(usage):
    """Normalize one request. Missing cache counters remain distinguishable from a reported zero."""
    counts: dict[str, int] = {key: 0 for key in USAGE_KEYS}
    counts["requests"] = 1
    inputs = usage.get("input_tokens", usage.get("prompt_tokens"))
    outputs = usage.get("output_tokens", usage.get("completion_tokens"))
    if type(inputs) is not int or type(outputs) is not int or inputs < 0 or outputs < 0:
        return counts
    counts.update(input=inputs, output=outputs, reportedRounds=1)
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens", usage.get("prompt_cache_hit_tokens"))
    if type(cached) is int and 0 <= cached <= inputs:
        counts.update(cachedInput=cached, cacheReportedInput=inputs, cacheReports=1)
    return counts


def line_ranges(lines):
    """Format contiguous visible source lines without storing an entry for each line."""
    result = []
    for _, group in groupby(enumerate(sorted(set(lines))), lambda pair: pair[1] - pair[0]):
        values = [line for _, line in group]
        result.append(str(values[0]) if len(values) == 1 else f"{values[0]}–{values[-1]}")
    return ", ".join(result)


def scrub(value):
    """Remove credentials and provider-private fields from display copies only."""
    if isinstance(value, dict):
        if value.get("type") in ("reasoning", "thinking", "redacted_thinking"):
            return {"type": "omitted"}
        return {k: ("[已隐藏]" if re.search(r"authorization|api[_-]?key|password|secret|token$|reasoning_content|encrypted_content|^thinking$|^analysis$|^reasoning$", str(k), re.I)
                    else scrub(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                nested = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                safe = scrub(nested)
                if safe != nested:
                    return json.dumps(safe, ensure_ascii=False)
        value = re.sub(r"(?i)(Bearer\s+|(?:api[_-]?key|password|secret|access_token)\s*[:=]\s*[\"']?)[^\s\"',;]+", r"\1[已隐藏]", value)
        return re.sub(r"\b(?:sk-|ghp_|github_pat_)[a-zA-Z0-9_-]{12,}", "[已隐藏]", value)
    return value


def tool_preview(arguments, result):
    """Build bounded, plain-text tool details for display, independently of the actual model input."""
    def preview(value):
        text = json.dumps(scrub(value), ensure_ascii=False, indent=2)
        return {"text": text[:12000], "chars": len(text), "truncated": len(text) > 12000}

    try:
        args = json.loads(arguments or "{}")
    except (ValueError, TypeError):
        args = "参数 JSON 无效"
    return {"arguments": preview(args), "result": preview(result)}
