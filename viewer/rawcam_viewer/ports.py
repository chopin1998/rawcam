"""Live CSI IDs and legacy archive keys, in recorder mask order."""

PORTS = ("csi0", "csi1", "csi3")
LEGACY_PORTS = dict(zip(("j6", "j7", "j8"), PORTS))
RECORDING_PORTS = (*PORTS, *LEGACY_PORTS)


def display_port(port):
    return LEGACY_PORTS.get(port.lower(), port).upper()
