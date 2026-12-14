package com.example;

/**
 * Encoder and decoder for the 9-byte binary wire protocol frame.
 *
 * Header layout (9 bytes total, all fields big-endian):
 *   Offset 0: protocolVersion  (1 byte,  unsigned 0-255)
 *   Offset 1: softwareVersion  (1 byte,  unsigned 0-255)
 *   Offset 2: dataLength       (3 bytes, unsigned 0-16,777,215)
 *   Offset 5: time             (4 bytes, unsigned 0-4,294,967,295, seconds since epoch)
 *
 * The body follows immediately after the 9-byte header.
 * dataLength must equal the actual body length in bytes.
 *
 * Fields narrower than their natural Java primitive width are packed
 * byte-by-byte via bit-shifting and masking, never via ByteBuffer.putInt()
 * or equivalent, which would write the full native width and overflow.
 */
public class ProtocolParser {

    private static final int HEADER_LENGTH = 9;
    private static final int PROTOCOL_VERSION_OFFSET = 0;
    private static final int SOFTWARE_VERSION_OFFSET = 1;
    private static final int DATA_LENGTH_OFFSET = 2;
    private static final int TIME_OFFSET = 5;

    private static final int MAX_BYTE_VALUE = 0xFF;
    private static final long MAX_1_BYTE = 0xFFL;
    private static final long MAX_3_BYTE = 0xFFFFFFL;
    private static final long MAX_4_BYTE = 0xFFFFFFFFL;

    /**
     * Encodes a Protocol into its binary wire format: a 9-byte header
     * followed by the body bytes.
     *
     * @param p the Protocol to encode
     * @return the encoded byte array
     * @throws IllegalArgumentException if any field is out of range or body is null
     */
    public byte[] encode(Protocol p) {
        int protocolVersion = p.getProtocolVersion();
        int softwareVersion = p.getSoftwareVersion();
        int dataLength = p.getDataLength();
        long time = p.getTime();
        byte[] body = p.getBody();

        if (body == null) {
            throw new IllegalArgumentException("Body must not be null");
        }
        if (protocolVersion < 0 || protocolVersion > MAX_1_BYTE) {
            throw new IllegalArgumentException(
                    "protocolVersion out of range (0-255): " + protocolVersion);
        }
        if (softwareVersion < 0 || softwareVersion > MAX_1_BYTE) {
            throw new IllegalArgumentException(
                    "softwareVersion out of range (0-255): " + softwareVersion);
        }
        if (dataLength < 0 || dataLength > MAX_3_BYTE) {
            throw new IllegalArgumentException(
                    "dataLength out of range (0-16777215): " + dataLength);
        }
        if (time < 0 || time > MAX_4_BYTE) {
            throw new IllegalArgumentException(
                    "time out of range (0-4294967295): " + time);
        }
        if (dataLength != body.length) {
            throw new IllegalArgumentException(
                    "dataLength (" + dataLength + ") does not match body length (" + body.length + ")");
        }

        byte[] frame = new byte[HEADER_LENGTH + body.length];

        // 1-byte field: protocolVersion
        frame[PROTOCOL_VERSION_OFFSET] = (byte) (protocolVersion & 0xFF);

        // 1-byte field: softwareVersion
        frame[SOFTWARE_VERSION_OFFSET] = (byte) (softwareVersion & 0xFF);

        // 3-byte big-endian field: dataLength (narrower than native 4-byte int)
        frame[DATA_LENGTH_OFFSET]     = (byte) ((dataLength >> 16) & 0xFF);
        frame[DATA_LENGTH_OFFSET + 1] = (byte) ((dataLength >> 8) & 0xFF);
        frame[DATA_LENGTH_OFFSET + 2] = (byte) (dataLength & 0xFF);

        // 4-byte big-endian field: time (stored as long but wire width is 4 bytes)
        frame[TIME_OFFSET]     = (byte) ((time >> 24) & 0xFF);
        frame[TIME_OFFSET + 1] = (byte) ((time >> 16) & 0xFF);
        frame[TIME_OFFSET + 2] = (byte) ((time >> 8) & 0xFF);
        frame[TIME_OFFSET + 3] = (byte) (time & 0xFF);

        // Copy body after the header
        System.arraycopy(body, 0, frame, HEADER_LENGTH, body.length);

        return frame;
    }

    /**
     * Decodes a binary wire protocol frame into a Protocol object.
     *
     * @param frame the raw bytes (9-byte header + body)
     * @return the decoded Protocol
     * @throws IllegalArgumentException if the frame is truncated, has inconsistent
     *                                  dataLength, or contains out-of-range values
     */
    public Protocol decode(byte[] frame) {
        if (frame == null) {
            throw new IllegalArgumentException("Frame must not be null");
        }
        if (frame.length < HEADER_LENGTH) {
            throw new IllegalArgumentException(
                    "Frame too short for header: expected at least " + HEADER_LENGTH + " bytes, got " + frame.length);
        }

        // 1-byte field: protocolVersion
        int protocolVersion = frame[PROTOCOL_VERSION_OFFSET] & 0xFF;

        // 1-byte field: softwareVersion
        int softwareVersion = frame[SOFTWARE_VERSION_OFFSET] & 0xFF;

        // 3-byte big-endian field: dataLength
        int dataLength = ((frame[DATA_LENGTH_OFFSET] & 0xFF) << 16)
                | ((frame[DATA_LENGTH_OFFSET + 1] & 0xFF) << 8)
                | (frame[DATA_LENGTH_OFFSET + 2] & 0xFF);

        // 4-byte big-endian field: time
        long time = ((long) (frame[TIME_OFFSET] & 0xFF) << 24)
                | ((long) (frame[TIME_OFFSET + 1] & 0xFF) << 16)
                | ((long) (frame[TIME_OFFSET + 2] & 0xFF) << 8)
                | ((long) (frame[TIME_OFFSET + 3] & 0xFF));

        // Validate dataLength against actual frame content
        int actualBodyLength = frame.length - HEADER_LENGTH;
        if (dataLength != actualBodyLength) {
            throw new IllegalArgumentException(
                    "dataLength (" + dataLength + ") does not match actual body length (" + actualBodyLength + ")");
        }

        // Extract body
        byte[] body = new byte[actualBodyLength];
        System.arraycopy(frame, HEADER_LENGTH, body, 0, actualBodyLength);

        return new Protocol(protocolVersion, softwareVersion, dataLength, time, body);
    }
}
