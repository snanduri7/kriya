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
        SystemLauncher systemLauncher = null;
        ClassPathXmlApplicationContext springContext = null;
        Connection connection = null;
        Session session = null;
        MessageProducer producer = null;
        MessageConsumer consumer = null;
        Ignite ignite = null;

        try {
            // 1. Start embedded Qpid broker
            systemLauncher = new SystemLauncher();
            Map<String, Object> brokerConfig = new HashMap<>();
            brokerConfig.put("type", "Memory");
            brokerConfig.put("initialConfigurationLocation",
                    MainApplication.class.getClassLoader().getResource("qpid-initial-config.json").toExternalForm());
            brokerConfig.put("initialSystemPropertiesLocation",
                    MainApplication.class.getClassLoader().getResource("system.properties").toExternalForm());
            brokerConfig.put("startupLoggedToSystemOut", true);
            systemLauncher.startup(brokerConfig);

            // 2. Load Spring applicationContext.xml
            springContext = new ClassPathXmlApplicationContext("applicationContext.xml");
            ConnectionFactory connectionFactory = (ConnectionFactory) springContext.getBean("qpidConnectionFactory");
            String queueName = (String) springContext.getBean("queueName");

            // 3. Start Ignite via direct-ignition-start
            ignite = Ignition.start("ignite-config.xml");

            // 4. Build a Protocol with non-empty body and in-range timestamp (seconds since epoch)
            byte[] body = new byte[]{10, 20, 30, 40, 50};
            long time = Instant.now().getEpochSecond();
            int protocolVersion = 1;
            int softwareVersion = 2;
            int dataLength = body.length;
            Protocol original = new Protocol(protocolVersion, softwareVersion, dataLength, time, body);

            // 5. Encode
            ProtocolParser parser = new ProtocolParser();
            byte[] encoded = parser.encode(original);

            // 6. Send as JMS BytesMessage through embedded broker
            connection = connectionFactory.createConnection();
            connection.start();
            session = connection.createSession(false, Session.AUTO_ACKNOWLEDGE);
            Queue queue = session.createQueue(queueName);
            producer = session.createProducer(queue);
            producer.setDeliveryMode(DeliveryMode.NON_PERSISTENT);

            BytesMessage outMessage = session.createBytesMessage();
            outMessage.writeBytes(encoded);
            producer.send(outMessage);

            // 7. Receive with bounded timeout
            consumer = session.createConsumer(queue);
            Message received = consumer.receive(10000);
            if (received == null) {
                throw new RuntimeException("No message received within timeout");
            }
            if (!(received instanceof BytesMessage)) {
                throw new RuntimeException("Received message is not a BytesMessage");
            }
            BytesMessage inMessage = (BytesMessage) received;
            byte[] receivedBytes = new byte[inMessage.getBodyLength()];
            inMessage.readBytes(receivedBytes);

            // 8. Decode
            Protocol decoded = parser.decode(receivedBytes);

            // 9. Compare field by field and byte by byte
            if (decoded.getProtocolVersion() != original.getProtocolVersion()) {
                throw new RuntimeException("protocolVersion mismatch: expected " + original.getProtocolVersion() + " got " + decoded.getProtocolVersion());
            }
            if (decoded.getSoftwareVersion() != original.getSoftwareVersion()) {
                throw new RuntimeException("softwareVersion mismatch: expected " + original.getSoftwareVersion() + " got " + decoded.getSoftwareVersion());
            }
            if (decoded.getDataLength() != original.getDataLength()) {
                throw new RuntimeException("dataLength mismatch: expected " + original.getDataLength() + " got " + decoded.getDataLength());
            }
            if (decoded.getTime() != original.getTime()) {
                throw new RuntimeException("time mismatch: expected " + original.getTime() + " got " + decoded.getTime());
            }
            if (!Arrays.equals(decoded.getBody(), original.getBody())) {
                throw new RuntimeException("body mismatch: expected " + Arrays.toString(original.getBody()) + " got " + Arrays.toString(decoded.getBody()));
            }

            // 10. Put decoded Protocol in Ignite cache under a fixed key
            IgniteCache<String, Protocol> cache = ignite.getOrCreateCache("protocol-cache");
            String cacheKey = "test-protocol-key";
            cache.put(cacheKey, decoded);

            // 11. Get back and compare again
            Protocol fromCache = cache.get(cacheKey);
            if (fromCache == null) {
                throw new RuntimeException("No value found in cache for key: " + cacheKey);
            }
            if (!fromCache.equals(decoded)) {
                throw new RuntimeException("Cache round-trip mismatch: expected " + decoded + " got " + fromCache);
            }

            // All comparisons succeeded
            System.out.println("[RESULT] PASS");
            System.out.println("[VERIFICATION] PASS");

        } catch (Exception e) {
            System.err.println("FAILURE: " + e.getMessage());
            e.printStackTrace(System.err);
            System.exit(1);
        } finally {
            // Close resources in reverse order, keeping original exception
            Exception closeException = null;

            if (consumer != null) {
                try { consumer.close(); } catch (Exception e) { if (closeException == null) closeException = e; }
            }
            if (producer != null) {
                try { producer.close(); } catch (Exception e) { if (closeException == null) closeException = e; }
            }
            if (session != null) {
                try { session.close(); } catch (Exception e) { if (closeException == null) closeException = e; }
            }
            if (connection != null) {
                try { connection.close(); } catch (Exception e) { if (closeException == null) closeException = e; }
            }
            if (ignite != null) {
                try { ignite.close(); } catch (Exception e) { if (closeException == null) closeException = e; }
            }
            if (springContext != null) {
                try { springContext.close(); } catch (Exception e) { if (closeException == null) closeException = e; }
            }
            if (systemLauncher != null) {
                try { systemLauncher.shutdown(); } catch (Exception e) { if (closeException == null) closeException = e; }
            }

            if (closeException != null) {
                System.err.println("Error during resource cleanup: " + closeException.getMessage());
                closeException.printStackTrace(System.err);
            }
        }
    }
}