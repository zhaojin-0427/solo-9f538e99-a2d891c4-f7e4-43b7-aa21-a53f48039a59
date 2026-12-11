"""UDS (ISO 14229) / OBD-II (ISO 15031) payload decoding.

Only the generic structure needed for the pairing report is interpreted:
request SID, positive-response SID (request SID + 0x40), negative response
``7F <SID> <NRC>`` (with the special ``0x78 responsePending``), plus small
convenience decoders for common OBD mode-01 PIDs.
"""

from __future__ import annotations

from typing import Optional

__all__ = [
    "SERVICE_NAMES", "NRC_NAMES", "decode_request", "decode_response",
    "decode_obd_pid", "is_pending_nrc", "SID_TESTER_PRESENT",
]

SID_TESTER_PRESENT = 0x3E

SERVICE_NAMES: dict[int, str] = {
    0x01: "OBD_MODE_01_CURRENT_POWERTRAIN_DATA",
    0x02: "OBD_MODE_02_FREEZE_FRAME_DATA",
    0x03: "OBD_MODE_03_STORED_DIAGNOSTIC_TROUBLE_CODES",
    0x04: "OBD_MODE_04_CLEAR_DIAGNOSTIC_TROUBLE_CODES",
    0x05: "OBD_MODE_05_TEST_RESULTS",
    0x06: "OBD_MODE_06_ON_BOARD_MONITORING_TEST_RESULTS",
    0x07: "OBD_MODE_07_PENDING_DIAGNOSTIC_TROUBLE_CODES",
    0x08: "OBD_MODE_08_CONTROL_OPERATION",
    0x09: "OBD_MODE_09_VEHICLE_INFORMATION",
    0x0A: "OBD_MODE_0A_PERMANENT_DIAGNOSTIC_TROUBLE_CODES",
    0x10: "UDS_DIAGNOSTIC_SESSION_CONTROL",
    0x11: "UDS_ECU_RESET",
    0x14: "UDS_CLEAR_DIAGNOSTIC_INFORMATION",
    0x19: "UDS_READ_DTC_INFORMATION",
    0x22: "UDS_READ_DATA_BY_IDENTIFIER",
    0x23: "UDS_READ_MEMORY_BY_ADDRESS",
    0x27: "UDS_SECURITY_ACCESS",
    0x28: "UDS_COMMUNICATION_CONTROL",
    0x2E: "UDS_WRITE_DATA_BY_IDENTIFIER",
    0x31: "UDS_ROUTINE_CONTROL",
    0x34: "UDS_REQUEST_DOWNLOAD",
    0x35: "UDS_REQUEST_UPLOAD",
    0x36: "UDS_TRANSFER_DATA",
    0x37: "UDS_REQUEST_TRANSFER_EXIT",
    0x3D: "UDS_WRITE_MEMORY_BY_ADDRESS",
    0x3E: "UDS_TESTER_PRESENT",
    0x85: "UDS_CONTROL_DTC_SETTING",
    0x86: "UDS_RESPONSE_ON_EVENT",
    0x87: "UDS_LINK_CONTROL",
    0xA0: "OBD_MODE_A0_...",
}

NRC_NAMES: dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x25: "noResponseFromSubnetComponent",
    0x26: "failurePreventsExecutionOfRequestedAction",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x35: "invalidKey",
    0x36: "exceedNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted",
    0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
    0x92: "voltageTooHigh",
    0x93: "voltageTooLow",
}

PENDING_NRC = 0x78


def hx(b: Optional[bytes]) -> Optional[str]:
    return b.hex().upper() if b is not None else None


def is_pending_nrc(payload: bytes) -> bool:
    return len(payload) >= 3 and payload[0] == 0x7F and payload[2] == PENDING_NRC


def service_name(sid: int) -> str:
    return SERVICE_NAMES.get(sid, f"UNKNOWN_SERVICE_0x{sid:02X}")


def nrc_name(code: int) -> str:
    return NRC_NAMES.get(code, f"UNKNOWN_NRC_0x{code:02X}")


def decode_request(payload: bytes) -> Optional[dict]:
    """Decode a reassembled UDS request PDU."""
    if not payload:
        return None
    sid = payload[0]
    sub = payload[1] if len(payload) > 1 else None
    data = payload[2:] if len(payload) > 2 else b""
    out = {
        "sid": f"0x{sid:02X}",
        "sid_int": sid,
        "service": f"{sid:02X}",
        "service_name": service_name(sid),
        "uds_hex": payload.hex().upper(),
        "subfunction": f"0x{sub:02X}" if sub is not None else None,
        "data_hex": data.hex().upper() if data else "",
    }
    # OBD mode 01/02/05/06/07/09 carry a PID / info-type byte right after SID.
    if sid in (0x01, 0x02, 0x05, 0x06, 0x07, 0x09) and sub is not None:
        out["pid"] = f"{sub:02X}"
        out["pid_int"] = sub
        if sid == 0x09 and sub == 0x02:
            out["info_type"] = "VIN"
        elif sid == 0x09 and sub == 0x04:
            out["info_type"] = "CALID"
        elif sid == 0x09 and sub == 0x0A:
            out["info_type"] = "ECU_NAME"
        else:
            decoded = decode_obd_pid(sub, data) if sid == 0x01 else None
            if decoded:
                out["pid_decoded"] = decoded
    return out


def decode_response(payload: bytes, request_sid: Optional[int] = None) -> Optional[dict]:
    """Decode a reassembled UDS response PDU.

    Returns a dict with ``kind`` ``positive``/``negative`` (or ``pending`` for
    the special ``7F .. 78``), plus human-readable fields.
    """
    if not payload:
        return None

    # Negative response: 7F <request SID> <NRC> [optional...]
    if payload[0] == 0x7F and len(payload) >= 3:
        req_sid = payload[1]
        nrc = payload[2]
        extra = payload[3:]
        kind = "pending" if nrc == PENDING_NRC else "negative"
        return {
            "kind": kind,
            "positive": False,
            "response_sid": "7F",
            "service": f"{req_sid:02X}",
            "service_name": service_name(req_sid),
            "request_sid_int": req_sid,
            "nrc": f"{nrc:02X}",
            "nrc_int": nrc,
            "nrc_name": nrc_name(nrc),
            "is_pending": nrc == PENDING_NRC,
            "uds_hex": payload.hex().upper(),
            "data_hex": extra.hex().upper() if extra else "",
        }

    rsp_sid = payload[0]
    req_sid_echo = rsp_sid - 0x40 if rsp_sid >= 0x40 else None
    data = payload[1:]
    out = {
        "kind": "positive",
        "positive": True,
        "response_sid": f"{rsp_sid:02X}",
        "service": f"{req_sid_echo:02X}" if req_sid_echo is not None else f"{rsp_sid:02X}",
        "service_name": service_name(req_sid_echo) if req_sid_echo is not None else service_name(rsp_sid),
        "request_sid_int": req_sid_echo,
        "uds_hex": payload.hex().upper(),
        "data_hex": data.hex().upper() if data else "",
        "nrc": None,
        "nrc_name": None,
        "is_pending": False,
    }

    # OBD mode 01 positive response: 41 <PID> <data...>
    if req_sid_echo == 0x01 and len(data) >= 1:
        pid = data[0]
        out["pid"] = f"{pid:02X}"
        out["pid_int"] = pid
        decoded = decode_obd_pid(pid, data[1:])
        if decoded:
            out["pid_decoded"] = decoded
    # OBD mode 09 response: 49 <info type> <count> <data...>
    elif req_sid_echo == 0x09 and len(data) >= 2:
        itype = data[0]
        out["info_type"] = f"{itype:02X}"
        if itype == 0x02 and len(data) >= 3:
            vin_bytes = data[2:]
            try:
                vin = vin_bytes.decode("ascii", errors="replace").strip("\x00 ").strip()
                out["vin"] = vin
            except Exception:
                pass
    # UDS ReadDataByIdentifier positive: 62 <DID high> <DID low> <data...>
    elif req_sid_echo == 0x22 and len(data) >= 2:
        did = (data[0] << 8) | data[1]
        out["did"] = f"{did:04X}"
        out["did_data_hex"] = data[2:].hex().upper()
        try:
            text = data[2:].decode("ascii", errors="strict").strip("\x00 ")
            if all(32 <= ord(c) < 127 for c in text):
                out["did_text"] = text
                # DID F190 is the standard VIN identifier (17 ASCII chars).
                if did == 0xF190 and len(data[2:]) >= 17:
                    out["vin"] = data[2:2 + 17].decode("ascii").strip("\x00 ")
        except UnicodeDecodeError:
            pass
    return out


def decode_obd_pid(pid: int, d: bytes) -> Optional[dict]:
    """Small table of common mode-01 PID formulas (SAE J1979)."""
    try:
        if pid == 0x04 and len(d) >= 1:  # engine load %
            return {"name": "engine_load", "value": round(d[0] * 100 / 255, 2), "unit": "%"}
        if pid == 0x05 and len(d) >= 1:  # coolant temp °C
            return {"name": "engine_coolant_temperature", "value": d[0] - 40, "unit": "degC"}
        if pid == 0x0C and len(d) >= 2:  # engine rpm
            return {"name": "engine_speed", "value": round(((d[0] << 8) | d[1]) / 4, 2), "unit": "rpm"}
        if pid == 0x0D and len(d) >= 1:  # vehicle speed
            return {"name": "vehicle_speed", "value": d[0], "unit": "km/h"}
        if pid == 0x0F and len(d) >= 1:  # intake air temp
            return {"name": "intake_air_temperature", "value": d[0] - 40, "unit": "degC"}
        if pid == 0x11 and len(d) >= 1:  # throttle position
            return {"name": "throttle_position", "value": round(d[0] * 100 / 255, 2), "unit": "%"}
        if pid == 0x2F and len(d) >= 1:  # fuel level
            return {"name": "fuel_tank_level", "value": round(d[0] * 100 / 255, 2), "unit": "%"}
        if pid == 0x00 and len(d) >= 4:  # supported PIDs bitmap
            return {"name": "supported_pids_bitmap", "value": d.hex().upper(), "unit": "bitmap"}
        if pid == 0x1C and len(d) >= 1:  # OBD requirements
            return {"name": "obd_compliance", "value": d[0], "unit": "code"}
        if pid == 0x31 and len(d) >= 2:  # commanded evaporative purge
            return {"name": "commanded_evap_purge", "value": round(((d[0] << 8) | d[1]) * 100 / 65535, 2), "unit": "%"}
        if pid == 0x42 and len(d) >= 2:  # control module voltage
            return {"name": "control_module_voltage", "value": round(((d[0] << 8) | d[1]) / 1000, 3), "unit": "V"}
        if pid == 0x5C and len(d) >= 1:  # engine oil temp
            return {"name": "engine_oil_temperature", "value": d[0] - 40, "unit": "degC"}
    except Exception:
        return None
    return {"name": f"pid_0x{pid:02X}_raw", "value": d.hex().upper(), "unit": "hex"} if d else None
