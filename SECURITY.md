# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it privately with
[Report a vulnerability](https://github.com/hsk-dk/home-assistant-thermex/security/advisories/new).
You need a GitHub account.

Say which version you use, what happens and how to reproduce it. Leave your API
password out of logs and screenshots.

There is no guaranteed response time.

## Supported versions

Only the latest release gets fixes. Please check that the problem is still there
after updating.

## Known limitation

The hood's own API is not encrypted, so the API password crosses your local network
in clear text. The integration cannot change that; see
[Network and privacy](README.md#network-and-privacy).
