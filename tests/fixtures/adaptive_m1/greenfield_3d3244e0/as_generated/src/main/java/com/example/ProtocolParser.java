package com.example;

/**
 * Encoder and decoder for the custom binary wire protocol.
 *
 * <p>Header layout (9 bytes total, all fields big-endian):
 * <ul>
 *   <li>protocolVersion – 1 byte  (unsigned 0–255)</li>
 *   <li>softwareVersion – 1 byte  (unsigned 0–255)</li>
 *   <li>dataLength      – 3 bytes (unsigned 0–16 777 215)</li>
 *   <li>time            – 4 bytes (unsigned 32-bit seconds since epoch)</li>
 * </ul>
 *
 * <p>The body (payload) immediately follows the 9-byte header and is
 * {@code dataLength} bytes long.
 *
 * <p>Fields narrower than their natural Java primitive width are packed
 * and unpacked byte-by-byte via bit-shifting and masking, never via
 * {@code ByteBuffer.putInt()} or similar native-width methods.
 */
public class ProtocolParser {

    private static final int HEADER_LENGTH = 9;

    private static final int OFFSET_PROTOCOL_VERSION  = 0;
    private static final int OFFSET_SOFTWARE_VERSION  = 1;
    private static final int OFFSET_DATA_LENGTH       = 2;
    private static final int OFFSET_TIME              = 5;

    /**
     * Encodes a {@link Protocol} into its binary wire representation
     * (9-byte header followed by the body).
     *
     * @param p the protocol to encode
     * @return the encoded frame
     * @throws IllegalArgumentException if any field is out of range
     * @throws NullPointerException     if {@code p} is null
     */
    public byte[] encode(Protocol p) {
        if (p == null) {
            throw new NullPointerException("Protocol must not be null");
        }

        int protocolVersion = p.getProtocolVersion();
        int softwareVersion = p.getSoftwareVersion();
        int dataLength      = p.getDataLength();
        long time           = p.getTime();
        byte[] body         = p.getBody();

        // --- range checks ---------------------------------------------------
        if (protocolVersion < 0 || protocolVersion > 0xFF) {
            throw new IllegalArgumentException(
                    "protocolVersion out of range [0..255]: " + protocolVersion);
        }
        if (softwareVersion < 0 || softwareVersion > 0xFF) {
            throw new IllegalArgumentException(
                    "softwareVersion out of range [0..255]: " + softwareVersion);
        }
        if (dataLength < 0 || dataLength > 0xFFFFFF) {
            throw new IllegalArgumentException(
                    "dataLength out of range [0..16777215]: " + dataLength);
        }
        if (time < 0 || time > 0xFFFFFFFFL) {
            throw new IllegalArgumentException(
                    "time out of range [0..4294967295]: " + time);
        }
        if (body == null) {
            throw new NullPointerException("body must not be null");
        }
        if (body.length != dataLength) {
            throw new IllegalArgumentException(
                    "body.length (" + body.length + ") does not match dataLength ("
                            + dataLength + ")");
        }

        // --- allocate exact-size frame --------------------------------------
        byte[] frame = new byte[HEADER_LENGTH + body.length];

        // --- 1-byte fields (manual byte-by-byte packing) -------------------
        frame[OFFSET_PROTOCOL_VERSION] = (byte) (protocolVersion & 0xFF);
        frame[OFFSET_SOFTWARE_VERSION] = (byte) (softwareVersion & 0xFF);

        // --- 3-byte big-endian dataLength (narrower than native int) -------
        frame[OFFSET_DATA_LENGTH]     = (byte) ((dataLength >> 16) & 0xFF);
        frame[OFFSET_DATA_LENGTH + 1] = (byte) ((dataLength >> 8)  & 0xFF);
        frame[OFFSET_DATA_LENGTH + 2] = (byte) (dataLength & 0xFF);

        // --- 4-byte big-endian time (matches int width, but written
        //     manually for consistency and to guard against sign issues
        //     since the Java type is long) ----------------------------------
        frame[OFFSET_TIME]     = (byte) ((time >> 24) & 0xFF);
        frame[OFFSET_TIME + 1] = (byte) ((time >> 16) & 0xFF);
        frame[OFFSET_TIME + 2] = (byte) ((time >> 8)  & 0xFF);
        frame[OFFSET_TIME + 3] = (byte) (time & 0xFF);

        // --- body -----------------------------------------------------------
        System.arraycopy(body, 0, frame, HEADER_LENGTH, body.length);

        return frame;
    }

    /**
     * Decodes a binary wire frame (9-byte header + body) into a
     * {@link Protocol} instance.
     *
     * @param frame the raw bytes to decode
     * @return the decoded protocol
     * @throws IllegalArgumentException if the frame is truncated, the
     *                                  declared dataLength does not match
     *                                  the actual remaining bytes, or any
     *                                  field value is out of range
     * @throws NullPointerException     if {@code frame} is null
     */
    public Protocol decode(byte[] frame) {
        if (frame == null) {
            throw new NullPointerException("frame must not be null");
        }
        if (frame.length < HEADER_LENGTH) {
            throw new IllegalArgumentException(
                    "Truncated frame: expected at least " + HEADER_LENGTH
                            + " bytes for the header but got " + frame.length);
        }

        // --- 1-byte fields (mask with 0xFF first since Java bytes are signed)
        int protocolVersion = frame[OFFSET_PROTOCOL_VERSION] & 0xFF;
        int softwareVersion = frame[OFFSET_SOFTWARE_VERSION] & 0xFF;

        // --- 3-byte big-endian dataLength -----------------------------------
        int dataLength = ((frame[OFFSET_DATA_LENGTH]     & 0xFF) << 16)
                       | ((frame[OFFSET_DATA_LENGTH + 1] & 0xFF) << 8)
                       |  (frame[OFFSET_DATA_LENGTH + 2] & 0xFF);

        // --- 4-byte big-endian time -----------------------------------------
        long time = ((long) (frame[OFFSET_TIME]     & 0xFF) << 24)
                  | ((long) (frame[OFFSET_TIME + 1] & 0xFF) << 16)
                  | ((long) (frame[OFFSET_TIME + 2] & 0xFF) << 8)
                  |  (long) (frame[OFFSET_TIME + 3] & 0xFF);

        // --- consistency check: body length must match dataLength -----------
        int expectedTotal = HEADER_LENGTH + dataLength;
        if (frame.length != expectedTotal) {
            throw new IllegalArgumentException(
                    "Frame length mismatch: declared dataLength=" + dataLength
                            + " expects total frame size " + expectedTotal
                            + " but actual frame size is " + frame.length);
        }

        // --- extract body ---------------------------------------------------
        byte[] body = new byte[dataLength];
        System.arraycopy(frame, HEADER_LENGTH, body, 0, dataLength);

        return new Protocol(protocolVersion, softwareVersion, dataLength, time, body);
    }
}
