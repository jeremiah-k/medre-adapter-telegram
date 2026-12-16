# Development

Install the package with its test extra and run the quality gate.

```sh
python -m pip install '.[test]'
python -m pytest
.trunk/trunk check --all --no-fix --ci
```

The SDK-free suite runs against the wheel with MEDRE installed and aiogram
absent. The SDK suite runs aiogram against a loopback Bot API server with
synthetic credentials. Before releasing, install the built wheel with released
MEDRE and exercise a bridge route with a second adapter; the
[optional Matrix example](examples/matrix-telegram.yaml) is one such route.
Verify chat and topic isolation, poll restart and duplicate admission, token
redaction, and message flow in each direction.
