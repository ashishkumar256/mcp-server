# Kubernetes AI Agent Helm Chart

This chart deploys the Kubernetes AI agent and configures its Groq API key through a Kubernetes Secret.

## Configure the Groq API key

Pass the key with Helm's `--set` option:

```bash
helm upgrade --install ai-agent ./charts/ai-agent \
  --namespace ai --create-namespace \
  --set credentials.groqApiKey=xyz
```

The chart creates a Secret named `<release-name>-credentials` with the key `GROQ_API_KEY`, then exposes it to the AI agent container through `secretKeyRef`.

For an actual key, quote the value in your shell:

```bash
--set credentials.groqApiKey='your-groq-api-key'
```

If the value contains Helm `--set` special characters such as commas, escape them or use `--set-string` / `--set-file` as appropriate.

## Use an existing Secret

To avoid storing the API key in Helm release values, create/manage the Secret outside this chart and reference it:

```bash
kubectl create secret generic groq-api \
  --namespace ai \
  --from-literal=GROQ_API_KEY='your-groq-api-key'

helm upgrade --install ai-agent ./charts/ai-agent \
  --namespace ai \
  --set credentials.existingSecret=groq-api
```

When `credentials.existingSecret` is set, the existing Secret must contain the `GROQ_API_KEY` key. Leave `credentials.groqApiKey` empty.

**Security note:** Helm stores values supplied with `--set` in its release data. For production, prefer an externally managed Secret or a secrets-management integration.
