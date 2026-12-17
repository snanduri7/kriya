package com.example;

import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class ProtocolParserTest {

    private final ProtocolParser parser = new ProtocolParser();

    @Test
    void roundTripAllFieldsAndPayloadBytes() {
        int protocolVersion = 42;
        int softwareVersion = 7;
        byte[] body = new byte[]{1, 2, 3, (byte) 0xFF, (byte) 0x80, 0, 127};
        int dataLength = body.length;
        long time = 1_700_000_000L; // seconds since epoch, fits in 4 bytes unsigned

        Protocol original = new Protocol(protocolVersion, softwareVersion, dataLength, time, body);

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
    void roundTripEmptyBody() {
        int protocolVersion = 1;
        int softwareVersion = 2;
        int dataLength = 0;
        long time = 1_000_000L;
        byte[] body = new byte[0];

        Protocol original = new Protocol(protocolVersion, softwareVersion, dataLength, time, body);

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
    void rejectTruncatedFrame() {
        // A frame shorter than the 9-byte header must be rejected
        byte[] shortFrame = new byte[]{0x01, 0x02, 0x03};
        assertThrows(IllegalArgumentException.class, () -> parser.decode(shortFrame));
    }

    @Test
    void rejectLengthMismatch() {
        // Encode a valid protocol, then corrupt the frame by appending extra bytes
        // so that the actual frame length does not match the declared dataLength
        int dataLength = 3;
        long time = 500_000L;
        byte[] body = new byte[]{10, 20, 30};
        Protocol p = new Protocol(1, 2, dataLength, time, body);

        byte[] encoded = parser.encode(p);

        // Append an extra byte to make the frame longer than declared
        byte[] corrupted = new byte[encoded.length + 1];
        System.arraycopy(encoded, 0, corrupted, 0, encoded.length);
        corrupted[corrupted.length - 1] = 0x00;

        assertThrows(IllegalArgumentException.class, () -> parser.decode(corrupted));
    }

    @Test
    void rejectOutOfRangeProtocolVersion() {
        // protocolVersion is 1 byte unsigned (0-255); 256 is out of range
        byte[] body = new byte[]{1};
        Protocol p = new Protocol(256, 1, body.length, 1000L, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }

    @Test
    void rejectNegativeProtocolVersion() {
        // protocolVersion is unsigned; negative is out of range
        byte[] body = new byte[]{1};
        Protocol p = new Protocol(-1, 1, body.length, 1000L, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }

    @Test
    void rejectOutOfRangeSoftwareVersion() {
        // softwareVersion is 1 byte unsigned (0-255); 256 is out of range
        byte[] body = new byte[]{1};
        Protocol p = new Protocol(1, 256, body.length, 1000L, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }

    @Test
    void rejectTimeExceedingFourBytes() {
        // time is stored in 4 bytes unsigned (max 4294967295); a value exceeding that is out of range
        byte[] body = new byte[]{1};
        long tooLargeTime = 4_294_967_296L; // 2^32, exceeds 4-byte unsigned max
        Protocol p = new Protocol(1, 1, body.length, tooLargeTime, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }

    @Test
    void rejectNegativeTime() {
        // time is unsigned 32-bit seconds; negative is out of range
        byte[] body = new byte[]{1};
        Protocol p = new Protocol(1, 1, body.length, -1L, body);
        assertThrows(IllegalArgumentException.class, () -> parser.encode(p));
    }
}
