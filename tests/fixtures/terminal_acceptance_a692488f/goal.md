# Goal: Java 17 Spring XML application - embedded Qpid JMS + embedded Ignite + custom binary protocol

Build and RUN one single-module Java 17 Maven application in this workspace. At run time it loads a Spring XML context, starts an
embedded Qpid Broker-J broker and an embedded Ignite node, sends one binary-encoded Protocol frame through a real JMS queue,
decodes it, stores it in a real Ignite cache, reads it back, verifies everything, shuts down cleanly and exits 0.

Use the enabled skills as the authority for their technology: `binary-wire-protocol` (the 9-byte header and every wire rule),
`qpid` (embedded Broker-J 9.2.1 startup, its configuration resources, AMQP/JMS connectivity) and `ignite-java17` (Ignite 2.18.0
embedded on Java 17, its JVM flags, shutdown). Never invent an API, wire layout or configuration property they do not give.

## Fixed versions
Java 17; Spring Framework 5.3.29 with XML configuration (no Spring Boot); Apache Qpid Broker-J 9.2.1 (embedded);
Qpid JMS Client 1.16.0 with `javax.jms`; Apache Ignite 2.18.0; JUnit 5 for tests. Do not change a mandated version.

## Files (package `com.example`, one responsibility each)
1. `pom.xml` - all dependencies above, Java 17, and a run configuration that starts the application in a FORKED `java` process
   carrying the `ignite-java17` JVM flags: exec-maven-plugin `exec:exec` (never `exec:java`), main class `${exec.mainClass}` with
   default `com.example.MainApplication`. Run command: `mvn -q compile exec:exec`.
2. `src/main/java/com/example/Protocol.java` - exactly these fields: `int protocolVersion; int softwareVersion; int dataLength;
   long time; byte[] body;`, a public five-argument constructor, getters, `equals` (body compared by content), consistent
   `hashCode`, `toString`, and `java.io.Serializable`.
3. `src/main/java/com/example/ProtocolParser.java` - `byte[] encode(Protocol p)` and `Protocol decode(byte[] frame)`, exactly the
   `binary-wire-protocol` format: header layout, offsets, widths, byte order, timestamp unit and range, `dataLength` semantics;
   reject truncated, inconsistent, out-of-range and overflowing input with an exception; never truncate silently.
4. `src/test/java/com/example/ProtocolParserTest.java` - round trip of every field and payload byte, empty body as the skill
   defines it, and at least three rejection cases (truncated frame, length mismatch, out-of-range value).
5. `src/main/resources/applicationContext.xml` - the Spring beans the application uses (the JMS connection factory and queue
   name at least). The application loads it and really uses its beans.
6. `src/main/resources/ignite-config.xml` - only the Ignite `IgniteConfiguration` bean (single node, application-owned work
   directory, a cache configuration for the protocol cache).
7. `src/main/resources/qpid-initial-config.json` and `src/main/resources/system.properties` - the broker configuration exactly
   as the `qpid` skill shapes it, both passed to the broker as real `java.net.URL` strings from the class loader.
8. `src/main/java/com/example/MainApplication.java` - `main` orchestrates the whole flow below and owns every lifecycle.

## Integration decision (already chosen)
Ignite start-up mechanism: **direct-ignition-start**. `ignite-config.xml` defines only a plain `IgniteConfiguration` bean (no
`IgniteSpringBean` anywhere) and `MainApplication` starts the node ONCE with `Ignition.start("ignite-config.xml")`, uses that one
instance for both put and get, and closes it once at the end. `applicationContext.xml` contains no Ignite bean.

## Runtime flow (MainApplication)
Load `applicationContext.xml` -> start the embedded Qpid broker -> start Ignite from `ignite-config.xml` -> build a Protocol with
a non-empty body and an in-range timestamp -> encode -> send as a JMS `BytesMessage` through the embedded broker -> receive with a
bounded timeout and read the whole body -> decode -> compare field by field and byte by byte -> put the decoded Protocol in the
Ignite cache under a fixed key -> get it back and compare again -> close JMS, Ignite, broker and Spring context (also on failure,
keeping the original exception) -> print `[RESULT] PASS` with `System.out.println` only after every comparison really succeeded, and exit 0. Any failure
prints the cause and exits non-zero. No mocks, in-memory queues or HashMaps in place of the broker or the cache.

## Verification (how each part is proven)
- Every source file and resource: the Maven build compiles and packages (`compile`).
- The protocol rules: `ProtocolParserTest` passes (`test`).
- The broker configuration, the Spring context, JMS delivery, the Ignite cache and clean shutdown: proven only by RUNNING the
  application (`application_runtime`) - exit code 0 and `[RESULT] PASS` in its real output. Do not verify these by inspection.

## Done when
`mvn -q test` passes, `mvn -q compile exec:exec` exits 0 with `[RESULT] PASS` printed after real broker delivery and a real Ignite
put/get, and every resource shuts down. Report the exact build and run commands and their real output. If anything fails or
cannot be verified, say so; never claim success without that evidence.
