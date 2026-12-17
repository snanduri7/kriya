package com.example;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class ProtocolParserTest {

    private final ProtocolParser parser = new ProtocolParser();

    @Test
    void roundTripPreservesAllFieldsAndPayload() {
        byte[] body = new byte[]{1, 2, 3, 4, 5};
        Protocol original = new Protocol(1, 2, body.length, 1000L, body);

        byte[] encoded = parser.encode(original);
        Protocol decoded = parser.decode(encoded);

        assertEquals(original.getProtocolVersion(), decoded.getProtocolVersion());
        assertEquals(original.getSoftwareVersion(), decoded.getSoftwareVersion());
        assertEquals(original.getDataLength(), decoded.getDataLength());
        assertEquals(original.getTime(), decoded.getTime());
        assertArrayEquals(original.getBody(), decoded.getBody());
        assertEquals(original, decoded);
    }

    @Test
    void roundTripWithEmptyBody() {
        Protocol original = new Protocol(0, 0, 0, 0L, new byte[0]);

        byte[] encoded = parser.encode(original);
        Protocol decoded = parser.decode(encoded);

        assertEquals(0, decoded.getProtocolVersion());
        assertEquals(0, decoded.getSoftwareVersion());
        assertEquals(0, decoded.getDataLength());
        assertEquals(0L, decoded.getTime());
        assertArrayEquals(new byte[0], decoded.getBody());
        assertEquals(original, decoded);
    }

    @Test
    void rejectsTruncatedFrame() {
        // Frame shorter than 9-byte header
        byte[] truncated = new byte[]{1, 2, 3};
        assertThrows(IllegalArgumentException.class, () -> parser.decode(truncated));
    }

    @Test
    void rejectsLengthMismatch() {
        // Encode a valid protocol, then tamper with the frame length
        byte[] body = new byte[]{10, 20, 30};
        Protocol p = new Protocol(1, 1, 3, 500L, body);
        byte[] encoded = parser.encode(p);

        // Add extra bytes to make frame longer than expected
        byte[] longer = new byte[encoded.length + 2];
        System.arraycopy(encoded, 0, longer, 0, encoded.length);
        assertThrows(IllegalArgumentException.class, () -> parser.decode(longer));
    }

    @Test
    void rejectsOutOfRangeProtocolVersion() {
        // protocolVersion > 255
        byte[] body = new byte[]{1};
        Protocol p = new Protocol(256, 0, 1, 100L, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }

    @Test
    void rejectsOutOfRangeTime() {
        // time > 4294967295
        byte[] body = new byte[]{1};
        Protocol p = new Protocol(0, 0, 1, 4294967296L, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }

    @Test
    void rejectsNegativeTime() {
        byte[] body = new byte[]{1};
        Protocol p = new Protocol(0, 0, 1, -1L, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }
}