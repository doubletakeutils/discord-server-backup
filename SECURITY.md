# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in this project, please report it
responsibly:

1. **Do NOT open a public GitHub issue** for security vulnerabilities
2. Email the maintainers directly (see README for contact)
3. Include as much detail as possible: steps to reproduce, potential impact,
   and suggested fixes

## What to Expect

- Acknowledgment within 48 hours
- Status update within 7 days
- Fix timeline depends on severity

## Supported Versions

| Version | Supported |
|---------|-----------|
| 1.1.x   | Yes       |
| 1.0.x   | No        |

## Security Considerations

This tool handles sensitive data:

- **Bot tokens** are encrypted at rest using Windows DPAPI
- **Backup files** contain full server content — treat them as private
- **No network transmission** of backup data — everything stays local

If you find a way to extract tokens, access backup data without authorization,
or compromise the DPAPI encryption, please report it immediately.
