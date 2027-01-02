// One request on stdin, one Touch ID prompt, one line on stdout: "<nonce> <digest> granted|denied|none <code>".
import CoreGraphics
import Foundation
import LocalAuthentication

struct Ask: Decodable { let nonce, digest, reason: String; let allow_password: Bool; let timeout_s: Double }

guard let ask = try? JSONDecoder().decode(Ask.self, from: FileHandle.standardInput.readDataToEndOfFile()),
      !ask.nonce.isEmpty, !ask.digest.isEmpty, !ask.reason.isEmpty, ask.timeout_s > 0, ask.timeout_s <= 600 else { exit(64) }

func answer(_ text: String) -> Never {
    print(ask.nonce, ask.digest, text)
    exit(0)
}

// nil: no window session. false: a different user has the screen.
let session = CGSessionCopyCurrentDictionary() as? [String: Any]
guard session?[kCGSessionOnConsoleKey as String] as? Bool == true else { answer("none no-screen") }

let context = LAContext()  // one context for one request
context.touchIDAuthenticationAllowableReuseDuration = 0  // an earlier unlock of the screen is not an approval
context.localizedCancelTitle = "Deny"
let policy: LAPolicy = ask.allow_password ? .deviceOwnerAuthentication : .deviceOwnerAuthenticationWithBiometrics
if !ask.allow_password { context.localizedFallbackTitle = "" }  // no password button

func failure(_ error: Error?) -> String {
    guard let error = error as NSError?, error.domain == LAErrorDomain else { return "none unknown" }
    return error.code == LAError.Code.userCancel.rawValue ? "denied" : "none \(error.code)"
}

var problem: NSError?
guard context.canEvaluatePolicy(policy, error: &problem) else { answer("none \(problem?.code ?? 0)") }
context.evaluatePolicy(policy, localizedReason: ask.reason) { granted, error in answer(granted ? "granted" : failure(error)) }
Thread.sleep(forTimeInterval: ask.timeout_s)  // the reply comes on a different thread
context.invalidate()
exit(75)
