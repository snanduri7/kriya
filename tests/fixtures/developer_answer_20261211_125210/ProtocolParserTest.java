package com.example;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

public class ProtocolParserTest {

    private final ProtocolParser parser = new ProtocolParser();

    @Test
    public void testRoundTrip() {
        // Test with non-empty body
        byte[] body = {1, 2, 3, 4, 5};
        Protocol original = new Protocol(1, 2, 5, 1698765432L, body);
        
        byte[] encoded = parser.encode(original);
        Protocol decoded = parser.decode(encoded);
        
        assertEquals(original, decoded);
        
        // Test with empty body
        Protocol originalEmpty = new Protocol(10, 20, 0, 1234567890L, new byte[0]);
        byte[] encodedEmpty = parser.encode(originalEmpty);
        Protocol decodedEmpty = parser.decode(encodedEmpty);
        
        assertEquals(originalEmpty, decodedEmpty);
    }

    @Test
    public void testRoundTripVariousValues() {
        // Test various field values
        byte[] body = "Hello World".getBytes();
        Protocol original = new Protocol(255, 128, 11, 4294967295L, body);
        
        byte[] encoded = parser.encode(original);
        Protocol decoded = parser.decode(encoded);
        
        assertEquals(original, decoded);
    }

    @Test
    public void testTruncatedFrame() {
        // Test truncated frame (less than header length)
        byte[] truncated = new byte[8]; // Less than 9-byte header
        
        IllegalArgumentException exception = assertThrows(
            IllegalArgumentException.class,
            () -> parser.decode(truncated)
        );
        
        assertTrue(exception.getMessage().contains("Frame is truncated"));
    }

    @Test
    public void testLengthMismatch() {
        // Test frame where data length in header doesn't match actual frame size
        byte[] frame = new byte[15]; // 9-byte header + 6 bytes body
        frame[2] = (byte) 0;         // dataLength high byte
        frame[3] = (byte) 0;         // dataLength middle byte
        frame[4] = (byte) 5;         // dataLength low byte (should be 6, not 5)
        
        IllegalArgumentException exception = assertThrows(
            IllegalArgumentException.class,
            () -> parser.decode(frame)
        );
        
        assertTrue(exception.getMessage().contains("Data length mismatch"));
    }

    @Test
    public void testInvalidDataLength() {
        // Test negative data length
        byte[] frame = new byte[9];
        frame[2] = (byte) 0x80; // This makes the 3-byte value negative when interpreted as signed
        frame[3] = (byte) 0x00;
        frame[4] = (byte) 0x00;
        
        IllegalArgumentException exception = assertThrows(
            IllegalArgumentException.class,
            () -> parser.decode(frame)
        );
        
        assertTrue(exception.getMessage().contains("Invalid data length"));
    }
}
