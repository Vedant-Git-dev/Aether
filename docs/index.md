---
title: "Aether"
summary: "Aether is a self-hosted personal agent that checks every action against a policy you wrote and records the decision in a tamper-evident log."
read_when:
  - You are new to Aether and want the map of the documentation
  - You want to know where to start
---

# Aether

Aether is a self-hosted personal AI agent. Ask it to check your calendar, draft
a reply, or follow up on a promise. Your rules determine which actions run
automatically and which need your approval.

## Start here

1. [Explore the sample panel](quickstart.md#try-the-panel) without connecting an account.
2. [Install Aether](quickstart.md#guided-install) locally or [deploy to Render](../DEPLOYMENT.md).
3. [Connect a chat channel](channels/index.md) and [add your first app](quickstart.md#first-connectors).
4. [Review the default policy](concepts/policy.md) before granting write access.

Read the [FAQ](start/faq.md) for costs and hosting requirements or
[troubleshooting](help/troubleshooting.md) if setup stops.

## Browse the docs

| Area | What it covers |
| --- | --- |
| [Getting started](quickstart.md) | Requirements, both install paths, first connectors, optional services. |
| [Why Aether](start/why-aether.md) | The policy gate, approvals, audit, and what Aether does not claim. |
| [Setup wizard](start/setup-wizard.md) | The keyboard-driven wizard, the answers file, the deploy engine, Render and Neon. |
| [Architecture](concepts/architecture.md) | Boot order, components, data flow, persistence, encryption, failure behavior. |
| [Policy](concepts/policy.md) | The deterministic classifier, the rule grammar, approvals. |
| [Sealed storage](concepts/sealed-storage.md) | What is encrypted at rest, the plaintext allowlist, key rotation. |
| [Channels](channels/index.md) | The web panel, Telegram, Discord, contact filtering, screen capture. |
| [Models](models/index.md) | Providers, model names, and the reasoning, image, audio, video, salience, and embedding slots. |
| [Workbench](tools/workbench.md) | Where sandbox jobs run and the provider ladder. |
| [Batch queue](tools/batch-queue.md) | Running background jobs in your own GitHub Actions queue. |
| [Configuration](reference/configuration.md) | Every environment variable and `config.yaml` field. |
| [Evaluation](reference/evaluation.md) | The golden set and the decisions it justifies. |
| [Troubleshooting](help/troubleshooting.md) | Boot failures, panel errors, channel problems, resetting. |
