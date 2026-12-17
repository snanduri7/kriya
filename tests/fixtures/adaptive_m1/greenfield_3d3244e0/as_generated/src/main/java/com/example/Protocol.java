package com.example;

import java.io.Serializable;
import java.util.Arrays;
import java.util.Objects;

public class Protocol implements Serializable {

    private static final long serialVersionUID = 1L;

    private final int protocolVersion;
    private final int softwareVersion;
    private final int dataLength;
    private final long time;
    private final byte[] body;

    public Protocol(int protocolVersion, int softwareVersion, int dataLength, long time, byte[] body) {
        this.protocolVersion = protocolVersion;
        this.softwareVersion = softwareVersion;
        this.dataLength = dataLength;
        this.time = time;
        this.body = body;
    }

    public int getProtocolVersion() {
        return protocolVersion;
    }

    public int getSoftwareVersion() {
        return softwareVersion;
    }

    public int getDataLength() {
        return dataLength;
    }

    public long getTime() {
        return time;
    }

    public byte[] getBody() {
        return body;
    }

    @Override
    public boolean equals(Object o) {
        if (this == o) return true;
        if (o == null || getClass() != o.getClass()) return false;
        Protocol other = (Protocol) o;
        return protocolVersion == other.protocolVersion
                && softwareVersion == other.softwareVersion
                && dataLength == other.dataLength
                && time == other.time
                && Arrays.equals(body, other.body);
    }

    @Override
    public int hashCode() {
        int result = Objects.hash(protocolVersion, softwareVersion, dataLength, time);
        result = 31 * result + Arrays.hashCode(body);
        return result;
    }

    @Override
    public String toString() {
        return "Protocol{" +
                "protocolVersion=" + protocolVersion +
                ", softwareVersion=" + softwareVersion +
                ", dataLength=" + dataLength +
                ", time=" + time +
                ", body=" + Arrays.toString(body) +
                '}';
    }
}
