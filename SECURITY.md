# Security policy

Aether is a single-owner application. The paired phone controls access to sealed data. A copy of a new deployment's database and bootstrap environment lacks the material needed to open stored content or approve a panel session. Bootstrap credentials may still authorize access to their infrastructure services. Protect and scope those credentials separately.

The backend handles authorized plaintext while a lease is active. A compromised live process, dependencies, devices, browsers or provider accounts can expose data they handle. Storage can reveal metadata such as ciphertext sizes, record counts and access timing. Treat pre-upgrade copies according to their original key custody and retention.

Use HTTPS, pin the origin during native enrollment, and keep the current encrypted recovery kit, receipt, database backup and offline recovery phrase. See the deployment guide for the phone-loss, migration and rollback procedures. [Deployment guide](DEPLOYMENT.md)

## Reporting a vulnerability

Send a private report through the repository's Security tab. Include the affected version, impact and reproducible steps using synthetic data. Keep credentials, personal data, recovery phrases and private database extracts out of the report.
