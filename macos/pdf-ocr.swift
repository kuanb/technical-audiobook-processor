import AppKit
import PDFKit
import Vision

private enum PDFOCRError: Error {
    case invalidInput
    case unreadablePage
}

private struct TextLine {
    let text: String
    let bounds: CGRect
}

private func pageText(_ page: PDFPage) throws -> String {
    let bounds = page.bounds(for: .cropBox)
    guard bounds.width > 0, bounds.height > 0 else { throw PDFOCRError.unreadablePage }
    let scale = min(3.5, 3000 / max(bounds.width, bounds.height))
    let size = CGSize(width: bounds.width * scale, height: bounds.height * scale)
    let thumbnail = page.thumbnail(of: size, for: .cropBox)
    guard let image = thumbnail.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        throw PDFOCRError.unreadablePage
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.automaticallyDetectsLanguage = true
    try VNImageRequestHandler(cgImage: image).perform([request])
    let lines = (request.results ?? []).compactMap { observation -> TextLine? in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        return TextLine(text: candidate.string, bounds: observation.boundingBox)
    }
    let left = lines.filter { $0.bounds.maxX <= 0.5 }
    let right = lines.filter { $0.bounds.minX > 0.5 }
    if Double(image.width) > Double(image.height) * 1.1,
       !left.isEmpty, !right.isEmpty, left.count + right.count == lines.count {
        // Keep the two pages in a scanned spread in sequence instead of interleaving lines.
        return [left, right].map {
            $0.sorted { $0.bounds.midY > $1.bounds.midY }.map(\.text).joined(separator: "\n")
        }.joined(separator: "\n\n")
    }
    return lines.map(\.text).joined(separator: "\n")
}

do {
    let args = CommandLine.arguments
    guard args.count >= 3,
          let document = PDFDocument(url: URL(fileURLWithPath: args[1])),
          !document.isLocked else { throw PDFOCRError.invalidInput }
    var pages: [String: String] = [:]
    for argument in args.dropFirst(2) {
        guard let number = Int(argument), number > 0, number <= document.pageCount,
              let page = document.page(at: number - 1) else {
            throw PDFOCRError.invalidInput
        }
        pages[argument] = try autoreleasepool { try pageText(page) }
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(pages))
} catch {
    FileHandle.standardError.write(Data("Local PDF text recognition failed.\n".utf8))
    exit(1)
}
