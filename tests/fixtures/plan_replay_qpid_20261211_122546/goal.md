# Goal: Java 17 Spring XML + Embedded Qpid JMS + Ignite + Binary Protocol

## 1. Objective

Build and execute a complete, single-module Java 17 Maven application integrating:

- Spring Framework 5.3.29 using XML configuration (no Spring Boot).
- Apache Qpid Broker-J 9.2.1 embedded in the application.
- Apache Qpid JMS Client 1.16.0 using `javax.jms`.
- Apache Ignite 2.18.0 as an embedded server node.
- Custom binary protocol: `Protocol.java` and `ProtocolParser.java`.

**Required end-to-end flow:**

Load Spring XML → start embedded Qpid broker → start embedded Ignite → construct Protocol → encode binary frame → send JMS BytesMessage through Qpid → receive BytesMessage → decode Protocol → verify all fields and payload bytes → store decoded data in Ignite → retrieve and verify → cleanly shut down.

All operations must execute against real components. Compilation, mocks, simulated operations or printed success messages alone are insufficient.

## 2. Mandatory Skills

Use these enabled Kriya Skills:

- `binary-wire-protocol`: exact 9-byte header, field widths/offsets, byte order, timestamp representation, length semantics, validation and overflow.
- `qpid`: Broker-J 9.2.1 embedded APIs, dependencies, configuration resources, AMQP/JMS connectivity and lifecycle.
- `ignite-java17`: Ignite 2.18.0 embedded setup, Java 17 JVM flags and shutdown.

Skills provide authoritative technology-specific knowledge. Do not invent APIs, protocol layouts or configuration properties. If a Skill is missing or conflicts with an explicit requirement, report the issue rather than silently guessing or overriding it.

## 3. Maven and Java 17

Create a valid `pom.xml` with the exact versions specified above.

Compile using Java 17. Include the actual dependencies needed for Spring XML, Qpid, JMS and Ignite.

Resolve genuine dependency conflicts without silently changing mandated versions.

Apply the `ignite-java17` JVM flags to the actual application process. When necessary, use a forked Java process rather than a Maven execution mode that fails to propagate those flags.

Provide reproducible build and execution commands.

## 4. Protocol.java

Create `com.example.Protocol` with exactly these five data fields:

```java
int protocolVersion;
int softwareVersion;
int dataLength;
long time;
byte[] body;
```

Implement a public five-argument constructor, public getters, correct `equals(Object)`, consistent `hashCode()` and useful `toString()`.

Equality must compare every field, including `body` using byte-array content equality. Handle invalid/null values according to the protocol rules.

Preserve the specified Java types. If storing Protocol objects directly in Ignite, implement the necessary serialization behavior.

## 5. ProtocolParser.java

Create `com.example.ProtocolParser` with:

```java
byte[] encode(Protocol protocol);
Protocol decode(byte[] encoded);
```

Implement the precise binary wire format from `binary-wire-protocol`.

Requirements:

- Exact 9-byte header layout and field offsets.
- Correct wire widths and byte order.
- Correct timestamp units and valid range.
- Correct `dataLength` and body-length semantics.
- Preservation of every payload byte.
- Rejection of malformed, truncated or inconsistent frames.
- Rejection of unsupported field values and overflow.
- No silent truncation or invented encoding rules.

Java `int`/`long` field sizes may exceed their wire representations; never assume native Java primitive widths match the 9-byte header.

Use a valid, in-range timestamp for the successful execution. Do not automatically use epoch milliseconds if the Skill's wire format cannot represent them.

Verify encode/decode round-trip, field equality, payload preservation, malformed input and overflow rejection. Handle empty payloads according to the Skill.

## 6. Spring XML

Create `src/main/resources/applicationContext.xml`.

Use genuine Spring XML bean configuration for the application's required components. Load the context using Spring APIs and actually use its configured objects.

Establish coherent startup/shutdown ownership and deterministic initialization ordering.

Spring XML must participate in the execution. Do not substitute Spring Boot, annotations-only configuration or an unrelated hardcoded path.

Close the Spring context properly.

## 7. Embedded Qpid Broker-J

Start a real embedded Qpid Broker-J 9.2.1 instance using the startup API specified by the `qpid` Skill.

Provide mandatory configuration resources, including `qpid-initial-config.json` and `system.properties` where required.

Ensure these resources resolve at their actual runtime locations. Do not assume classpath lookup and filesystem lookup are interchangeable.

Start the broker before establishing JMS connections. Configure a compatible AMQP endpoint and queue, and handle port conflicts appropriately.

Use Qpid JMS Client 1.16.0 with `javax.jms` to connect to the actual embedded broker.

Stop the broker reliably during normal shutdown and failure recovery.

## 8. Real JMS Message Flow

Implement:

1. Construct a valid Protocol object with nonempty binary body.
2. Encode it using ProtocolParser.
3. Open a real JMS connection/session.
4. Create or obtain a queue, producer and consumer.
5. Write the encoded frame to a JMS BytesMessage.
6. Send the message through the embedded Qpid broker.
7. Receive it using a bounded timeout.
8. Read the complete BytesMessage body.
9. Decode it using ProtocolParser.
10. Verify every field and payload byte matches the original.

Handle partial byte reads, message-type mismatch, null receives and JMS errors correctly.

**Do not replace real broker delivery with an in-memory queue, direct object copy or mock.**

Close JMS resources properly.

## 9. Embedded Ignite

Start a real Apache Ignite 2.18.0 server node inside the application process, following `ignite-java17`.

Create or obtain an actual Ignite cache.

Store the received/decoded Protocol or an explicitly defined representation preserving all protocol fields.

Retrieve the cached entry through Ignite APIs and verify complete equality with the original Protocol, including payload bytes.

Use a deterministic cache key and suitable single-node cache settings.

If storing Protocol objects directly, satisfy Ignite serialization requirements. A valid binary representation is also acceptable if decoded and verified after retrieval.

Use safe application-owned runtime directories. Never delete unrelated existing state.

**Do not substitute HashMap, local variables or mock caches for Ignite.**

Close Ignite correctly.

## 10. MainApplication.java

Create `com.example.MainApplication` with a standard Java `main` entry point.

Orchestrate the complete workflow:

1. Load Spring XML context and obtain configured components.
2. Start embedded Qpid Broker-J.
3. Start embedded Ignite.
4. Construct an original Protocol object with valid field values.
5. Encode the binary frame.
6. Send and receive through real JMS.
7. Decode and compare the Protocol.
8. Store the decoded data in Ignite.
9. Retrieve it and verify all protocol values.
10. Report results and close all resources.

Use consistent actual constructors and method signatures across files. Ensure XML bean definitions match real classes and configuration APIs.

Handle exceptions at their actual failing component. Preserve original failure causes during cleanup. Do not create duplicate lifecycle owners.

## 11. Integration and Verification

All components must work together in one runnable application.

**Required evidence:**

- Maven compilation succeeds.
- Spring XML context loads successfully.
- Embedded Qpid broker starts.
- Real JMS send/receive completes.
- Protocol encoding/decoding preserves all fields and payload bytes.
- Real Ignite starts, stores and retrieves the data.
- Retrieved values match the original Protocol.
- Resources shut down correctly.

Use focused tests and ordinary project build tools to verify relevant behavior. Include meaningful negative protocol checks.

Execute the actual application; do not rely solely on compilation or unit tests.

A successful process must exit with code `0`. Any mandatory failure or comparison mismatch must produce a nonzero exit status and meaningful diagnostic output.

A `[RESULT] PASS` message is allowed only after every required operation and comparison genuinely succeeds. It must not be hardcoded or emitted unconditionally.

Capture actual runtime output and failure information. Model assertions and printed PASS markers are not independent execution evidence.

## 12. Reliability and Recovery

- Use bounded JMS receives; avoid indefinite waits.
- Handle port conflicts and application-owned runtime state.
- Support repeatable execution without unsafe data deletion.
- Close JMS, Ignite, broker and Spring resources on success or failure.
- Preserve meaningful exceptions and logs.
- When fixing integration failures, use actual existing class signatures and configuration files.
- Correct the root cause rather than changing unrelated components.
- Do not make meaningless edits to already-correct files simply to produce a diff.
- Do not weaken required functionality to pass compilation or tests.

## 13. Deliverables

Create the complete project in the actual workspace, including:

- `pom.xml`
- `Protocol.java`
- `ProtocolParser.java`
- `MainApplication.java`
- `applicationContext.xml`
- Required Qpid configuration resources
- Any additional genuinely necessary implementation files
- Focused tests where useful

Provide exact Maven build/run commands, actual compilation and execution results, final exit status, and any remaining failures.

Do not merely describe or print files without creating them.

## 14. Definition of Done

**SUCCESS requires all of the following:**

1. Java 17 Maven build succeeds.
2. Spring XML genuinely configures the application.
3. Embedded Qpid Broker-J starts.
4. Protocol uses the Skill-defined exact binary format.
5. Actual JMS BytesMessage send/receive succeeds.
6. Decoded Protocol matches the original field-by-field and byte-for-byte.
7. Real embedded Ignite cache put/get succeeds.
8. Retrieved data matches the original Protocol.
9. Required resources shut down cleanly.
10. Actual runtime evidence supports successful completion and exit code `0`.

If any required condition fails or remains unverified, report it truthfully instead of claiming success.

**Final objective:** A genuinely working, repeatable Java 17 Spring XML application demonstrating integrated Qpid JMS messaging, exact custom binary protocol serialization and embedded Apache Ignite cache operations, with trustworthy execution evidence.

**No Spring Boot, no fake messaging/cache, no invented wire format, no unconditional PASS, no unnecessary test harness or unrelated architecture.**