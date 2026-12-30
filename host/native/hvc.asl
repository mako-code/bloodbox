DefinitionBlock ("", "SSDT", 2, "BBX   ", "BBXCON  ", 1) {
    Scope (\_SB) {
        Device (VCON) {
            Name (_HID, "LNRO0005")
            Name (_UID, 7)
            Name (_CCA, One)
            Name (_CRS, ResourceTemplate () {
                Memory32Fixed (ReadWrite, 0xD0007000, 0x1000)
                Interrupt (ResourceConsumer, Edge, ActiveHigh, Exclusive) { 15 }
            })
        }
    }
}
