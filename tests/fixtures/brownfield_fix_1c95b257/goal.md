Fix this existing project, which today fails at startup with java.lang.ClassNotFoundException for org.apache.ignite.configuration.FileSystemConfiguration (raised while Spring loads src/main/resources/ignite-config.xml, property gridFileSystemConfiguration), so that the application starts and `mvn -q compile exec:exec` exits 0 and prints [RESULT] PASS.

Keep Apache Ignite at version 2.18.0, keep the plain IgniteConfiguration bean started with Ignition.start, and keep the protocol-cache cache configuration. Change only what the fix needs.
