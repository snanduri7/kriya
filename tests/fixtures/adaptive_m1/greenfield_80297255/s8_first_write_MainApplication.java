package com.example;

import org.apache.qpid.broker.SystemLauncher;
import org.apache.ignite.Ignite;
import org.apache.ignite.Ignition;
import org.apache.ignite.cache.CacheMode;
import org.springframework.context.support.ClassPathXmlApplicationContext;

import javax.jms.BytesMessage;
import javax.jms.Connection;
import javax.jms.ConnectionFactory;
import javax.jms.JMSException;
import javax.jms.Message;
import javax.jms.MessageConsumer;
import javax.jms.MessageProducer;
import javax.jms.Queue;
import javax.jms.Session;
import java.net.URL;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Map;

/**
 * Main application orchestrating the full runtime flow:
 * Spring context -> Qpid broker -> Ignite -> JMS send/receive -> Ignite cache put/get -> shutdown.
 */
public class MainApplication {

    private static final String CACHE_NAME = "protocolCache";
    private static final String CACHE_KEY = "protocol-key";
    private static final long RECEIVE_TIMEOUT_MS = 10000;

    public static void main(String[] args) {
        ClassPathXmlApplicationContext context = null;
        Connection connection = null;
        Session session = null;
        Ignite ignite = null;
        Exception primaryException = null;

        try {
            // 1. Load Spring XML context
            context = new ClassPathXmlApplicationContext("applicationContext.xml");

            // 2. Start embedded Qpid broker via SystemLauncher
            URL configUrl = MainApplication.class.getClassLoader().getResource("qpid-initial-config.json");
            URL sysPropsUrl = MainApplication.class.getClassLoader().getResource("system.properties");
            if (configUrl == null) {
                throw new IllegalStateException("Cannot find qpid-initial-config.json on classpath");
            }
            if (sysPropsUrl == null) {
                throw new IllegalStateException("Cannot find system.properties on classpath");
            }

            Map<String, Object> brokerConfig = new HashMap<>();
            brokerConfig.put("initialConfigurationLocation", configUrl.toExternalForm());
            brokerConfig.put("initialSystemPropertiesLocation", sysPropsUrl.toExternalForm());
            SystemLauncher.startup(brokerConfig);

            // 3. Start Ignite from ignite-config.xml
            ignite = Ignition.start("ignite-config.xml");

            // 4. Build a Protocol with non-empty body and in-range timestamp
            byte[] body = new byte[]{10, 20, 30, 40, 50, 60, 70, 80};
            long timestamp = 1700000000L; // in-range: within [0, 4294967295]
            Protocol original = new Protocol(1, 2, body.length, timestamp, body);

            // 5. Encode via ProtocolParser
            ProtocolParser parser = new ProtocolParser();
            byte[] encoded = parser.encode(original);

            // 6. Send as JMS BytesMessage through embedded broker
            ConnectionFactory connectionFactory = context.getBean("jmsConnectionFactory", ConnectionFactory.class);
            String queueName = context.getBean("queueName", String.class);

            connection = connectionFactory.createConnection();
            session = connection.createSession(false, Session.AUTO_ACKNOWLEDGE);
            Queue queue = session.createQueue(queueName);

            connection.start();

            MessageProducer producer = session.createProducer(queue);
            producer.setDeliveryMode(javax.jms.DeliveryMode.NON_PERSISTENT);

            BytesMessage outMessage = session.createBytesMessage();
            outMessage.writeBytes(encoded);
            producer.send(outMessage);

            // 7. Receive with bounded timeout and read the whole body
            MessageConsumer consumer = session.createConsumer(queue);
            Message received = consumer.receive(RECEIVE_TIMEOUT_MS);
            if (received == null) {
                throw new IllegalStateException("No message received within timeout");
            }
            if (!(received instanceof BytesMessage)) {
                throw new IllegalStateException("Received message is not a BytesMessage");
            }

            BytesMessage inMessage = (BytesMessage) received;
            byte[] receivedBytes = new byte[encoded.length];
            int bytesRead = inMessage.readBytes(receivedBytes);
            if (bytesRead != encoded.length) {
                throw new IllegalStateException("Expected " + encoded.length + " bytes but read " + bytesRead);
            }

            // 8. Decode
            Protocol decoded = parser.decode(receivedBytes);

            // 9. Compare field by field and byte by byte
            if (original.getProtocolVersion() != decoded.getProtocolVersion()) {
                throw new IllegalStateException("protocolVersion mismatch");
            }
            if (original.getSoftwareVersion() != decoded.getSoftwareVersion()) {
                throw new IllegalStateException("softwareVersion mismatch");
            }
            if (original.getDataLength() != decoded.getDataLength()) {
                throw new IllegalStateException("dataLength mismatch");
            }
            if (original.getTime() != decoded.getTime()) {
                throw new IllegalStateException("time mismatch");
            }
            if (!Arrays.equals(original.getBody(), decoded.getBody())) {
                throw new IllegalStateException("body bytes mismatch");
            }

            // 10. Put decoded Protocol in Ignite cache under fixed key
            var cache = ignite.getOrCreateCache(CACHE_NAME);
            cache.put(CACHE_KEY, decoded);

            // 11. Get it back and compare again
            Protocol fromCache = cache.get(CACHE_KEY);
            if (fromCache == null) {
                throw new IllegalStateException("Cache returned null for key: " + CACHE_KEY);
            }
            if (!original.equals(fromCache)) {
                throw new IllegalStateException("Cache round-trip comparison failed");
            }

            // All comparisons passed
            System.out.println("[RESULT] PASS");

        } catch (Exception e) {
            primaryException = e;
            System.err.println("FAILURE: " + e.getMessage());
            e.printStackTrace(System.err);
        } finally {
            // Close all resources, keeping the original exception
            Exception closeException = null;

            try {
                if (session != null) {
                    session.close();
                }
            } catch (Exception e) {
                closeException = e;
            }

            try {
                if (connection != null) {
                    connection.close();
                }
            } catch (Exception e) {
                if (closeException == null) closeException = e;
            }

            try {
                if (ignite != null) {
                    ignite.close();
                }
            } catch (Exception e) {
                if (closeException == null) closeException = e;
            }

            try {
                SystemLauncher.shutdown();
            } catch (Exception e) {
                if (closeException == null) closeException = e;
            }

            try {
                if (context != null) {
                    context.close();
                }
            } catch (Exception e) {
                if (closeException == null) closeException = e;
            }

            if (primaryException != null) {
                System.exit(1);
            } else if (closeException != null) {
                System.err.println("Shutdown error: " + closeException.getMessage());
                closeException.printStackTrace(System.err);
                System.exit(1);
            }
        }
    }
}