package com.antispeak.app

import com.antispeak.app.model.ProtocolMessage
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

/** Unit tests for antispeak://pair deep-link URI parsing. */
class PairingUriParserTest {
    @Test
    fun parsesValidDeepLink() {
        val uri = "antispeak://pair?host=192.168.1.161&port=8765&code=123456&fp=AA%3ABB"
        val parsed = ProtocolMessage.parsePairingUri(uri)
        assertNotNull(parsed)
        assertEquals("192.168.1.161", parsed?.host)
        assertEquals(8765, parsed?.port)
        assertEquals("123456", parsed?.code)
        assertEquals("AA:BB", parsed?.fingerprint)
    }

    @Test
    fun rejectsInvalidScheme() {
        assertNull(ProtocolMessage.parsePairingUri("https://example.com/?host=1&code=2"))
    }
}
