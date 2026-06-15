# Ledgers — Technical Overview

## What is a Ledger?

At its core, a **ledger** is an **append-only system of record** that logs a history of transactions or events. Instead of just overwriting a database row when a value changes, a ledger records *why* and *how* the value changed. The current state (such as an account balance) is always deterministically derived from that immutable log of past events.

In modern software architecture, ledgers generally fall into three categories:

1. **Financial Ledgers:** Systems built strictly around double-entry accounting principles to safely move money, track balances, and guarantee atomic financial operations.
2. **Distributed Ledgers (DLTs):** Decentralized systems (like blockchains) where a network of nodes uses a consensus mechanism to maintain an identical, tamper-proof copy of the log without a central authority.
3. **Cryptographic/Database Ledgers:** Centralized databases that use cryptographic hashing (like Merkle trees) to provide mathematically verifiable proof that historical data hasn't been maliciously altered.

---

## Public Repository Implementations

There are several excellent open-source implementations available, depending on the specific type of architecture you are looking for:

### 1. TigerBeetle

- **Type:** Financial Accounting Database
- **Description:** Built specifically to be a mission-critical, ultra-fast financial ledger. It enforces double-entry accounting natively and is designed to process over a million financial transactions per second with strict fault-tolerance guarantees.
- **Language:** Zig
- **Repository:** `tigerbeetle/tigerbeetle`
- **Local path:** `./tigerbeetle`

### 2. Formance Ledger

- **Type:** Programmable Fintech Ledger
- **Description:** A microservice-based financial core designed for fintechs, marketplaces, and payment platforms. It tracks multi-destination money movement and uses a built-in domain-specific language (Numscript) to model complex financial flows.
- **Language:** Go (backed by PostgreSQL)
- **Repository:** `formancehq/ledger`
- **Local path:** `./ledger`

### 3. Hyperledger Fabric

- **Type:** Enterprise Distributed Ledger (DLT)
- **Description:** Hosted by the Linux Foundation, Fabric is a permissioned blockchain framework. It separates the append-only transaction log from the "world state" database and allows developers to write business logic via smart contracts.
- **Languages:** Go, TypeScript, Java
- **Repository:** `hyperledger/fabric`
- **Local path:** `./fabric`

### 4. Apache BookKeeper

- **Type:** Distributed Log Storage
- **Description:** While not a financial ledger, BookKeeper provides the fundamental low-level architecture of a ledger: a highly scalable, fault-tolerant, append-only log of data streams. It is often used as the underlying storage backbone for distributed systems like Apache Pulsar.
- **Language:** Java
- **Repository:** `apache/bookkeeper`
- **Local path:** `./bookkeeper`
