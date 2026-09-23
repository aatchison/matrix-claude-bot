Put `bot.yaml` here (see `examples/bot.yaml`); it's mounted read-only at
`/config` in the bot and gateway containers. Without it the bot runs with
built-in defaults. In k8s this directory becomes a ConfigMap.
