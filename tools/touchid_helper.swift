// SearchBook Touch ID helper — native macOS (LocalAuthentication + CryptoKit)
// Modes:
//   touchid_helper probe                 → "CAPABLE" | "NOCAP" (เครื่องมี Touch ID + สแกนได้ไหม)
//   touchid_helper verify <chalHex> <keyPath>
//     → OK <signatureHex>  (ผ่าน Touch ID แล้ว)
//     → DENIED (ผู้ใช้ปฏิเสธ/กดพลาด/timeout), NOCAP, BADCHAL, KEYERR, SIGERR
// Exit codes: 0 ok, 2 usage, 3 badchal, 4 nocap, 5 denied, 6 keyerr, 7 sigerr
import Foundation
import CryptoKit
import LocalAuthentication

let args = CommandLine.arguments
let mode = args.count > 1 ? args[1] : "probe"

if mode == "probe" {
    let ctx = LAContext()
    var error: NSError?
    print(ctx.canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) ? "CAPABLE" : "NOCAP")
    exit(0)
}

guard mode == "verify", args.count >= 4 else {
    print("usage: touchid_helper probe | verify <challengeHex> <keyPath>")
    exit(2)
}
let chalHex = args[2]
let keyPath = args[3]

let chars = Array(chalHex.utf8)
guard chars.count % 2 == 0, chars.count >= 16 else { print("BADCHAL"); exit(3) }
var bytes = [UInt8]()
var bad = false
for i in stride(from: 0, to: chars.count, by: 2) {
    guard let b = UInt8(String(decoding: chars[i...i + 1], as: UTF8.self), radix: 16) else { bad = true; break }
    bytes.append(b)
}
if bad { print("BADCHAL"); exit(3) }
let challenge = Data(bytes)

let ctx = LAContext()
var laError: NSError?
guard ctx.canEvaluatePolicy(.deviceOwnerAuthentication, error: &laError) else {
    print("NOCAP"); exit(4)
}
let sem = DispatchSemaphore(value: 0)
var ok = false
Task {
    do {
        ok = try await ctx.evaluatePolicy(.deviceOwnerAuthentication,
                                          localizedReason: "ยืนยันตัวตนเพื่อเข้าสู่ SearchBook")
    } catch { ok = false }
    sem.signal()
}
sem.wait()
if !ok { print("DENIED"); exit(5) }

guard let keyData = FileManager.default.contents(atPath: keyPath),
      let priv = try? P256.Signing.PrivateKey(derRepresentation: keyData) else {
    print("KEYERR"); exit(6)
}
do {
    let sig = try priv.signature(for: challenge)
    print("OK " + sig.rawRepresentation.map { String(format: "%02x", $0) }.joined())
} catch {
    print("SIGERR"); exit(7)
}
