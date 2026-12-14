package com.example;

import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class ProtocolParserTest {

    private final ProtocolParser parser = new ProtocolParser();

    @Test
    void roundTripPreservesAllFieldsAndPayloadBytes() {
        byte[] body = new byte[]{10, 20, 30, (byte) 0xFF, 0, 1, 2, 3};
        Protocol original = new Protocol(1, 2, body.length, 1700000000L, body);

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
        byte[] body = new byte[0];
        Protocol original = new Protocol(0, 0, 0, 1000000L, body);

        byte[] encoded = parser.encode(original);
        Protocol decoded = parser.decode(encoded);

        assertEquals(0, decoded.getProtocolVersion());
        assertEquals(0, decoded.getSoftwareVersion());
        assertEquals(0, decoded.getDataLength());
        assertEquals(1000000L, decoded.getTime());
        assertNotNull(decoded.getBody());
        assertEquals(0, decoded.getBody().length);
        assertEquals(original, decoded);
    }

    @Test
    void rejectsTruncatedFrame() {
        byte[] shortFrame = new byte[5]; // less than 9-byte header
        assertThrows(IllegalArgumentException.class, () -> parser.decode(shortFrame));
    }

    @Test
    void rejectsLengthMismatch() {
        // Build a valid 9-byte header with dataLength=5 but only 3 body bytes
        byte[] frame = new byte[12];
        frame[0] = 1; // protocolVersion
        frame[1] = 2; // softwareVersion
        // dataLength = 5 (3 bytes big-endian at offset 2)
        frame[2] = 0;
        frame[3] = 0;
        frame[4] = 5;
        // time = 1000000 (4 bytes big-endian at offset 5)
        frame[5] = 0;
        frame[6] = 0x0F;
        frame[7] = 0x42;
        frame[8] = 0x40;
        // 3 body bytes (but dataLength says 5)
        frame[9] = 0xAA;
        frame[10] = 0xBB;
        frame[11] = 0xCC;

        assertThrows(IllegalArgumentException.class, () -> parser.decode(frame));
    }

    @Test
    void rejectsOutOfRangeProtocolVersion() {
        // protocolVersion = 256 which exceeds 1-byte unsigned range (0-255)
        Protocol invalid = new Protocol(256, 1, 0, 1000000L, new byte[0]);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(invalid));
    }

    @Test
    void rejectsNegativeProtocolVersion() {
        Protocol invalid = new Protocol(-1, 1, 0, 1000000L, new byte[0]);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(invalid));
    }

    @Test
    void rejectsNullBody() {
        Protocol invalid = new Protocol(1, 1, 0, 1000000L, null);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(invalid));
    }
}
