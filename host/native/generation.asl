DefinitionBlock ("", "DSDT", 2, "BBX   ", "BLOODBOX", 1) {
    Name (\_S5, Package (0x04) { 0x05, 0x05, Zero, Zero })
    Scope (\_SB) {
        Device (COM1) {
            Name (_HID, EisaId ("PNP0501"))
            Name (_UID, 0)
            Name (_CRS, ResourceTemplate () {
                IO (Decode16, 0x03F8, 0x03F8, 0x01, 0x08)
                Interrupt (ResourceConsumer, Edge, ActiveHigh, Exclusive) { 4 }
            })
        }
        Device (ROOT) {
            Name (_HID, "LNRO0005")
            Name (_UID, 0)
            Name (_CCA, One)
            Name (_CRS, ResourceTemplate () {
                Memory32Fixed (ReadWrite, 0xD0000000, 0x1000)
                Interrupt (ResourceConsumer, Edge, ActiveHigh, Exclusive) { 5 }
            })
        }
        Device (BLON) {
            Name (_HID, "LNRO0005")
            Name (_UID, 5)
            Name (_CCA, One)
            Name (_CRS, ResourceTemplate () {
                Memory32Fixed (ReadWrite, 0xD0006000, 0x1000)
                Interrupt (ResourceConsumer, Edge, ActiveHigh, Exclusive) { 12 }
            })
        }
        Device (VGEN) {
            Name (_HID, "BBX0001")
            Name (_CID, "VMGENCTR")
            Name (_UID, 0)
            Name (ADDR, Package (2) { 0xD0005000, Zero })
        }
        Device (EVNT) {
            Name (_HID, "ACPI0013")
            Name (_UID, 0)
            Name (_CRS, ResourceTemplate () {
                Interrupt (ResourceConsumer, Edge, ActiveHigh, Exclusive) { 9 }
            })
            Method (_EVT, 1, NotSerialized) {
                If (Arg0 == 9) { Notify (VGEN, 0x80) }
            }
        }
    }
}
