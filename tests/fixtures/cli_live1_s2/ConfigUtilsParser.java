/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */
package org.eclipse.aether.util;

import java.util.Arrays;
import java.util.Collections;
import java.util.List;

import static java.util.stream.Collectors.toList;

/**
 * Utility class to parse configuration strings that contain comma separated list of names into {@code List<String>}.
 *
 * @since 1.9.0
 */
public final class ConfigUtilsParser {

    private ConfigUtilsParser() {
        // hide constructor
    }

    /**
     * Utility method to parse configuration string that contains comma separated list of names into
     * {@code List<String>}, never returns {@code null}.
     *
     * @param commaSeparatedNames the comma separated names, may be {@code null} or empty
     * @return the parsed names as a list, never {@code null}
     */
    public static List<String> parseCommaSeparatedNames(String commaSeparatedNames) {
        if (commaSeparatedNames == null || commaSeparatedNames.trim().isEmpty()) {
            return Collections.emptyList();
        }
        return Arrays.stream(commaSeparatedNames.split(","))
                .filter(s -> !s.trim().isEmpty())
                .collect(toList());
    }

    /**
     * Utility method to parse configuration string that contains comma separated list of names into
     * {@code List<String>} with unique elements (duplicates, if any, are discarded), never returns {@code null}.
     *
     * @param commaSeparatedNames the comma separated names, may be {@code null} or empty
     * @return the parsed names as a list with unique elements, never {@code null}
     */
    public static List<String> parseCommaSeparatedUniqueNames(String commaSeparatedNames) {
        return parseCommaSeparatedNames(commaSeparatedNames).stream().distinct().collect(toList());
    }
}
