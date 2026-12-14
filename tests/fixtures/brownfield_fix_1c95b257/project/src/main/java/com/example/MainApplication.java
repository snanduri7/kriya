package com.example;

import org.apache.ignite.Ignite;
import org.apache.ignite.IgniteCache;
import org.apache.ignite.Ignition;
import org.apache.qpid.server.SystemLauncher;
import org.springframework.context.support.ClassPathXmlApplicationContext;

import javax.jms.BytesMessage;
import javax.jms.Connection;
import javax.jms.ConnectionFactory;
import javax.jms.DeliveryMode;
import javax.jms.Message;
import javax.jms.MessageConsumer;
import javax.jms.MessageProducer;
import javax.jms.Queue;
import javax.jms.Session;
import java.time.Instant;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Map;

public class MainApplication {

    public static void main(String[] args) {
        ClassPathXmlApplicationContext springContext = null;
        SystemLauncher systemLauncher = null;
        Connection jmsConnection = null;
        Ignite igniteInstance = null;

        try {
            // 1. Start embedded Qpid broker FIRST (before Spring context / JMS connection)
            systemLauncher = new SystemLauncher();
            Map<String, Object> brokerConfig = new HashMap<>();
            brokerConfig.put("type", "Memory");
            brokerConfig.put("initialConfigurationLocation",
                    MainApplication.class.getClassLoader().getResource("qpid-initial-config.json").toExternalForm());
            brokerConfig.put("initialSystemPropertiesLocation",
                    MainApplication.class.getClassLoader().getResource("system.properties").toExternalForm());
            brokerConfig.put("startupLoggedToSystemOut", true);
            systemLauncher.startup(brokerConfig);

            // 2. Load Spring XML context (provides JMS connection factory and queue name beans)
            springContext = new ClassPathXmlApplicationContext("applicationContext.xml");

            // 3. Start Ignite via direct-ignition-start (no IgniteSpringBean in XML)
            igniteInstance = Ignition.start("ignite-config.xml");

            // 4. Build a Protocol with non-empty body and in-range timestamp (seconds, fits 4 bytes)
            byte[] body = new byte[]{10, 20, 30, 40, 50};
            int protocolVersion = 1;
            int softwareVersion = 2;
            int dataLength = body.length;
            long time = Instant.now().getEpochSecond(); // seconds since epoch, fits in 32-bit unsigned

            Protocol original = new Protocol(protocolVersion, softwareVersion, dataLength, time, body);

            // 5. Encode
            ProtocolParser parser = new ProtocolParser();
            byte[] encoded = parser.encode(original);

            // 6. Send as JMS BytesMessage through embedded broker
            ConnectionFactory factory = (ConnectionFactory) springContext.getBean("qpidConnectionFactory");
            String queueName = (String) springContext.getBean("queueName");

            jmsConnection = factory.createConnection();
            jmsConnection.start();
            Session session = jmsConnection.createSession(false, Session.AUTO_ACKNOWLEDGE);
            Queue queue = session.createQueue(queueName);

            MessageProducer producer = session.createProducer(queue);
            producer.setDeliveryMode(DeliveryMode.NON_PERSISTENT);

            BytesMessage outMessage = session.createBytesMessage();
            outMessage.writeBytes(encoded);
            producer.send(outMessage);

            // 7. Receive with bounded timeout and read the whole body
            MessageConsumer consumer = session.createConsumer(queue);
            Message received = consumer.receive(10000);
            if (received == null) {
                throw new RuntimeException("No message received within timeout");
            }
            BytesMessage inMessage = (BytesMessage) received;
            byte[] receivedBytes = new byte[encoded.length];
            int bytesRead = inMessage.readBytes(receivedBytes);
            if (bytesRead != encoded.length) {
                throw new RuntimeException("Expected " + encoded.length + " bytes but read " + bytesRead);
            }

            // 8. Decode
            Protocol decoded = parser.decode(receivedBytes);

            // 9. Compare field by field and byte by byte
            if (decoded.getProtocolVersion() != original.getProtocolVersion()) {
                throw new RuntimeException("protocolVersion mismatch");
            }
            if (decoded.getSoftwareVersion() != original.getSoftwareVersion()) {
                throw new RuntimeException("softwareVersion mismatch");
            }
            if (decoded.getDataLength() != original.getDataLength()) {
                throw new RuntimeException("dataLength mismatch");
            }
            if (decoded.getTime() != original.getTime()) {
                throw new RuntimeException("time mismatch");
            }
            if (!Arrays.equals(decoded.getBody(), original.getBody())) {
                throw new RuntimeException("body mismatch");
            }

            // 10. Put decoded Protocol in Ignite cache under a fixed key
            IgniteCache<String, Protocol> cache = igniteInstance.getOrCreateCache("protocol-cache");
            String cacheKey = "test-protocol-key";
            cache.put(cacheKey, decoded);

            // 11. Get it back and compare again
            Protocol fromCache = cache.get(cacheKey);
            if (fromCache == null) {
                throw new RuntimeException("No value found in Ignite cache for key: " + cacheKey);
            }
            if (fromCache.getProtocolVersion() != decoded.getProtocolVersion()) {
                throw new RuntimeException("Cached protocolVersion mismatch");
            }
            if (fromCache.getSoftwareVersion() != decoded.getSoftwareVersion()) {
                throw new RuntimeException("Cached softwareVersion mismatch");
            }
            if (fromCache.getDataLength() != decoded.getDataLength()) {
                throw new RuntimeException("Cached dataLength mismatch");
            }
            if (fromCache.getTime() != decoded.getTime()) {
                throw new RuntimeException("Cached time mismatch");
            }
            if (!Arrays.equals(fromCache.getBody(), decoded.getBody())) {
                throw new RuntimeException("Cached body mismatch");
            }

            // All comparisons succeeded
            System.out.println("[RESULT] PASS");
            System.out.println("[VERIFICATION] PASS");

        } catch (Exception e) {
            System.err.println("FAILURE: " + e.getMessage());
            e.printStackTrace(System.err);
            System.out.println("[VERIFICATION] FAIL: " + e.getMessage());
            System.exit(1);
            return;
        } finally {
            // Close resources in reverse order, suppressing secondary exceptions
            try {
                if (jmsConnection != null) {
                    try { jmsConnection.close(); } catch (Exception ignored) {}
                }
            } catch (Exception ignored) {}
            try {
                if (igniteInstance != null) {
                    try { igniteInstance.close(); } catch (Exception ignored) {}
                }
            } catch (Exception ignored) {}
            try {
                if (systemLauncher != null) {
                    try { systemLauncher.shutdown(); } catch (Exception ignored) {}
                }
            } catch (Exception ignored) {}
            try {
                if (springContext != null) {
                    try { springContext.close(); } catch (Exception ignored) {}
                }
            } catch (Exception ignored) {}
        }
    }
}
