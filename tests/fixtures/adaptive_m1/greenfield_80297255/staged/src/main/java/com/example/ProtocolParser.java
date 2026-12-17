package com.example;

/**
 * Encoder and decoder for the 9-byte binary wire protocol format.
 *
 * <p>Header layout (9 bytes, big-endian):
 * <ul>
 *   <li>Byte 0:     protocolVersion (1 byte, unsigned 0-255)</li>
 *   <li>Byte 1:     softwareVersion (1 byte, unsigned 0-255)</li>
 *   <li>Bytes 2-4:  dataLength (3 bytes, big-endian unsigned 24-bit, 0-16777215)</li>
 *   <li>Bytes 5-8:  time (4 bytes, big-endian unsigned 32-bit seconds since epoch)</li>
 * </ul>
 *
 * <p>The body payload follows immediately after the 9-byte header.
 * The total frame length must equal 9 + dataLength.
 */
public class ProtocolParser {

    /** Size of the protocol header in bytes. */
    private static final int HEADER_SIZE = 9;

    /** Maximum value for a single unsigned byte field. */
    private static final int MAX_BYTE = 255;

    /** Maximum value for a 24-bit unsigned field (dataLength). */
    private static final int MAX_DATA_LENGTH = 0x00FF_FFFF; // 16777215

    /** Maximum value for a 32-bit unsigned field (time in seconds). */
    private static final long MAX_TIME = 0xFFFF_FFFFL; // 4294967295

    /**
     * Encodes a Protocol into a binary frame (9-byte header + body).
     *
     * @param p the protocol to encode
     * @return the encoded byte array
     * @throws IllegalArgumentException if any field is out of range
     */
    public byte[] encode(Protocol p) {
        int protocolVersion = p.getProtocolVersion();
        int softwareVersion = p.getSoftwareVersion();
        int dataLength = p.getDataLength();
        long time = p.getTime();
        byte[] body = p.getBody();

        // Validate ranges
        if (protocolVersion < 0 || protocolVersion > MAX_BYTE) {
            throw new IllegalArgumentException(
                    "protocolVersion out of range [0, 255]: " + protocolVersion);
        }
        if (softwareVersion < 0 || softwareVersion > MAX_BYTE) {
            throw new IllegalArgumentException(
                    "softwareVersion out of range [0, 255]: " + softwareVersion);
        }
        if (dataLength < 0 || dataLength > MAX_DATA_LENGTH) {
            throw new IllegalArgumentException(
                    "dataLength out of range [0, 16777215]: " + dataLength);
        }
        if (time < 0 || time > MAX_TIME) {
            throw new IllegalArgumentException(
                    "time out of range [0, 4294967295]: " + time);
        }

        // Validate body length matches dataLength
        if (body == null) {
            throw new IllegalArgumentException("body must not be null");
        }
        if (body.length != dataLength) {
            throw new IllegalArgumentException(
                    "dataLength (" + dataLength + ") does not match body.length (" + body.length + ")");
        }

        // Build the frame: 9-byte header + body
        byte[] frame = new byte[HEADER_SIZE + body.length];

        // Byte 0: protocolVersion (manual byte-by-byte packing)
        frame[0] = (byte) protocolVersion;

        // Byte 1: softwareVersion (manual byte-by-byte packing)
        frame[1] = (byte) softwareVersion;

        // Bytes 2-4: dataLength (3 bytes, big-endian, manual packing)
        frame[2] = (byte) ((dataLength >> 16) & 0xFF);
        frame[3] = (byte) ((dataLength >> 8) & 0xFF);
        frame[4] = (byte) (dataLength & 0xFF);

        // Bytes 5-8: time (4 bytes, big-endian, manual packing)
        frame[5] = (byte) ((time >> 24) & 0xFF);
        frame[6] = (byte) ((time >> 16) & 0xFF);
        frame[7] = (byte) ((time >> 8) & 0xFF);
        frame[8] = (byte) (time & 0xFF);

        // Body payload
        System.arraycopy(body, 0, frame, HEADER_SIZE, body.length);

        return frame;
    }

    /**
     * Decodes a binary frame into a Protocol.
     *
     * @param frame the raw bytes (9-byte header + body)
     * @return the decoded Protocol
     * @throws IllegalArgumentException if the frame is truncated, inconsistent,
     *                                  or contains out-of-range values
     */
    public Protocol decode(byte[] frame) {
        if (frame == null) {
            throw new IllegalArgumentException("frame must not be null");
        }
        if (frame.length < HEADER_SIZE) {
            throw new IllegalArgumentException(
                    "frame truncated: expected at least " + HEADER_SIZE + " bytes, got " + frame.length);
        }

        // Byte 0: protocolVersion
        int protocolVersion = frame[0] & 0xFF;

        // Byte 1: softwareVersion
        int softwareVersion = frame[1] & 0xFF;

        // Bytes 2-4: dataLength (3 bytes, big-endian)
        int dataLength = ((frame[2] & 0xFF) << 16)
                | ((frame[3] & 0xFF) << 8)
                | (frame[4] & 0xFF);

        // Bytes 5-8: time (4 bytes, big-endian)
        long time = ((long) (frame[5] & 0xFF) << 24)
                | ((long) (frame[6] & 0xFF) << 16)
                | ((long) (frame[7] & 0xFF) << 8)
                | ((long) (frame[8] & 0xFF));

        // Validate dataLength range (should always be valid from 3-byte read, but be explicit)
        if (dataLength < 0 || dataLength > MAX_DATA_LENGTH) {
            throw new IllegalArgumentException(
                    "dataLength out of range [0, 16777215]: " + dataLength);
        }

        // Validate time range
        if (time < 0 || time > MAX_TIME) {
            throw new IllegalArgumentException(
                    "time out of range [0, 4294967295]: " + time);
        }

        // Validate frame length consistency: frame.length must equal HEADER_SIZE + dataLength
        int expectedLength = HEADER_SIZE + dataLength;
        if (frame.length != expectedLength) {
            throw new IllegalArgumentException(
                    "frame length mismatch: expected " + expectedLength + " bytes (9 + dataLength "
                            + dataLength + "), got " + frame.length);
        }

        // Extract body
        byte[] body = new byte[dataLength];
        System.arraycopy(frame, HEADER_SIZE, body, 0, dataLength);

        return new Protocol(protocolVersion, softwareVersion, dataLength, time, body);
    }
}