# Goal: Spring XML + Embedded Qpid JMS + Apache Ignite 2.18.0 Integration


## 1. Application requirements

Create a complete, executable Java 17 Maven application using:
- Spring Framework 5.3.29 with XML configuration, not Spring Boot.
- Apache Ignite 2.18.0 running as an embedded node.
- Apache Qpid Broker-J 9.2.1 running as an embedded broker.
- Qpid JMS Client 1.16.0 using `javax.jms`.
- A custom binary protocol implemented in Java.

Use the three enabled workspace Skills: `binary-wire-protocol`, `qpid`, and `ignite-java17`.

Apply their version-specific instructions.

Do not invent APIs or configuration properties when the Skills specify them.


## 2. Protocol.java

Create `com.example.Protocol` representing a binary message.

The class must contain these members:
- `int protocolVersion`
- `int softwareVersion`
- `int dataLength`
- `long time`
- `byte[] body`

Provide a constructor accepting all five values, appropriate getters, and value-based equality that compares the byte-array contents rather than array references.

Do not hardcode equality results.


## 3. ProtocolParser.java

Create `com.example.ProtocolParser`.

Implement:
- `byte[] encode(Protocol protocol)`
- `Protocol decode(byte[] encoded)`

Requirements:
- Encode all protocol fields into the exact binary layout defined by the `binary-wire-protocol` Skill.
- Use its specified 9-byte header layout, field widths, byte order, timestamp representation and payload-length semantics.
- Decode the bytes back into a valid `Protocol` object.
- Validate truncated input, invalid lengths, malformed headers and unsupported protocol values as required by the Skill.
- Ensure the original and decoded objects have equivalent values, including identical payload bytes.
- Handle the `long time` field according to the Skill's explicit wire-range and overflow policy. Do not silently truncate a value that cannot be represented.
- Use the actual constructor and method signatures consistently throughout the application.

If the Skill does not resolve a required wire-format detail, report that ambiguity instead of silently inventing an incompatible format.


## 4. Spring XML integration

Create `applicationContext.xml` defining the application's required configuration and managed beans.

The main application must load the Spring XML context and use the configured components.

Do not substitute Spring Boot, annotations-only configuration or an unrelated execution path for the required XML integration.


## 5. Embedded Qpid JMS flow

Configure and launch the embedded Qpid Broker-J 9.2.1 broker.

Include all required resources, including `qpid-initial-config.json` and `system.properties`, even if the latter is legitimately empty.

The application must:
- Start the actual embedded broker.
- Establish a JMS connection through Qpid JMS 1.16.0.
- Create an original `Protocol` object containing a nonempty binary payload.
- Encode that object using `ProtocolParser.encode()`.
- Put the encoded bytes into a JMS `BytesMessage`.
- Send the message to a queue through the broker.
- Receive the message through JMS.
- Read the actual received bytes and decode them using `ProtocolParser.decode()`.
- Compare the decoded object to the original object field by field, including its payload bytes.

Do not bypass actual broker delivery with a direct in-memory copy.


## 6. Embedded Ignite 2.18.0

Start an embedded Apache Ignite 2.18.0 node using the version-specific guidance in `ignite-java17`.

Create or access an Ignite cache.

Store the decoded message or a correctly defined representation of its fields in Ignite.

Read the value back and verify that the retrieved content matches the original protocol values.

Do not substitute a local Java Map for Ignite.


## 7. End-to-end execution

Implement `MainApplication.java` to orchestrate this sequence:
- Load the Spring XML context.
- Start the embedded Qpid broker.
- Start the embedded Ignite node.
- Construct the original Protocol object.
- Encode the Protocol object.
- Send the encoded bytes over a real JMS BytesMessage.
- Receive the BytesMessage.
- Decode it into a Protocol object.
- Verify protocol round-trip equality.
- Store the decoded data in Ignite.
- Retrieve the data from Ignite.
- Verify cache round-trip equality.
- Close all resources safely and terminate the application.

Ensure successful startup, shutdown and proper exception handling.


## 8. Verification requirements

Provide a Maven build and an actual executable application entry point.

Compilation alone does not constitute success.

The application must genuinely execute the protocol, JMS and Ignite integration.

Report success only if all required operations have completed and all comparisons pass.

On any failed operation or comparison, report a specific failure and terminate unsuccessfully.

Do not emit an unconditional `[VERIFICATION] PASS` or equivalent marker.

Provide meaningful diagnostic output and an appropriate exit status.


## 9. Deliverables

Produce a complete Maven project containing the necessary Java classes, Spring XML configuration, Qpid configuration, Ignite configuration, resources and relevant tests.

The final result must include:
- Successful Java 17 compilation.
- Successful execution of the embedded broker.
- Successful BytesMessage send/receive.
- Successful Protocol encode/decode validation.
- Successful Ignite cache put/get validation.
- Correct resource cleanup.
- Evidence from real execution, not merely model-generated assertions.

If the application fails, preserve and report the actual error and identify the affected component without claiming successful verification. - Read the goal and if you have any questions ask before implementing
