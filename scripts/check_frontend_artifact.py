import re
import sys
from pathlib import Path


PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
GITHUB_TOKEN = re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
AWS_ACCESS_KEY = re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
URL_CREDENTIALS = re.compile(rb"\bhttps?://[^/\s:@]+:[^/\s@]+@")
CREDENTIAL_ASSIGNMENT = re.compile(
    rb"""(?ix)
    (?<![A-Z0-9_])(?P<quote>["']?)
    (?P<name>
      AWS_(?:ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN)
      |(?:[A-Z][A-Z0-9_]*_)?(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY|ACCESS_KEY|CLIENT_SECRET)
    )
    (?P=quote)\s*[:=]\s*["']?
    [A-Za-z0-9/+=_.-]{16,}
    """
)


def main() -> int:
    artifact = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("dist")
    if not artifact.is_dir():
        print(f"Artifact directory does not exist: {artifact}", file=sys.stderr)
        return 1

    findings: list[tuple[str, str]] = []
    api_route = artifact / "api" / "route"
    if api_route.exists() or api_route.is_symlink():
        findings.append(("api/route", "backend route found in frontend artifact"))

    patterns = (
        (b"ORS_API_KEY", "ORS_API_KEY reference"),
        (PRIVATE_KEY, "private key marker"),
        (GITHUB_TOKEN, "GitHub token signature"),
        (AWS_ACCESS_KEY, "AWS access key signature"),
        (URL_CREDENTIALS, "URL credentials"),
    )

    for path in artifact.rglob("*"):
        relative_path = path.relative_to(artifact).as_posix()
        if path.name == ".env" or path.name.startswith(".env."):
            findings.append((relative_path, "environment file"))
        if not path.is_file():
            continue

        content = path.read_bytes()
        for pattern, description in patterns:
            matched = pattern in content if isinstance(pattern, bytes) else pattern.search(content) is not None
            if matched:
                findings.append((relative_path, description))

        for match in CREDENTIAL_ASSIGNMENT.finditer(content):
            if match.group("name").upper() != b"VITE_CARTO_API_KEY":
                findings.append((relative_path, "credential-like assignment"))
                break

    if findings:
        for path, description in findings:
            print(f"Artifact check failed: {description} in {path}", file=sys.stderr)
        return 1

    print("Artifact check passed: no .env files, ORS_API_KEY references, credential signatures, or api/route.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
