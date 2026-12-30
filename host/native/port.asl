DefinitionBlock ("", "SSDT", 2, "BBX   ", "BBXPORT ", 1) {
    Scope (\_SB) {
        Device (VPRT) {
            Name (_HID, "LNRO0005")
            Name (_UID, 8)
            Name (_CCA, One)
            Name (_CRS, ResourceTemplate () {
                Memory32Fixed (ReadWrite, 0xD0008000, 0x1000)
                Interrupt (ResourceConsumer, Edge, ActiveHigh, Exclusive) { 14 }
            })
        }
    }
}
