DefinitionBlock ("", "SSDT", 2, "BBX   ", "BBXNET  ", 1) {
    Scope (\_SB) {
        Device (VNET) {
            Name (_HID, "LNRO0005")
            Name (_UID, 4)
            Name (_CCA, One)
            Name (_CRS, ResourceTemplate () {
                Memory32Fixed (ReadWrite, 0xD0004000, 0x1000)
                Interrupt (ResourceConsumer, Edge, ActiveHigh, Exclusive) { 10 }
            })
        }
    }
}
