# Security

This repository is the Tisney miner toolkit. It handles two secrets for you: the hotkey that signs an upload and the provider API key
that an upload seals. Please report a problem with either, or with the packaging and upload code, in private.

**How to report:** on GitHub, open the **Security** tab of this repository and choose **Report a vulnerability**. Please do not open a
public issue for a vulnerability, and never paste a real key, a recovery phrase or a wallet file anywhere, in a report or elsewhere.

**What is in scope:** this repository's code: the `tisney` command, the book contract, the reference agent and the local stand-in
platform. The platform server and the validators are separate projects.

**If you think a key leaked:** revoke it at your provider at once. Use a key made for this subnet only, with a spend limit.
