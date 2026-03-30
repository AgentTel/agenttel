/**
 * Export a DOM element to PDF using html2pdf.js.
 * Uses dynamic import so the library is only loaded when needed.
 */
export async function exportToPdf(
  element: HTMLElement,
  filename: string,
): Promise<void> {
  const html2pdf = (await import('html2pdf.js')).default

  const options = {
    margin: [10, 10, 10, 10],
    filename: filename.endsWith('.pdf') ? filename : `${filename}.pdf`,
    image: { type: 'jpeg', quality: 0.95 },
    html2canvas: {
      scale: 2,
      useCORS: true,
      logging: false,
    },
    jsPDF: {
      unit: 'mm',
      format: 'a4',
      orientation: 'portrait' as const,
    },
    pagebreak: { mode: ['avoid-all', 'css', 'legacy'] },
  }

  await html2pdf().set(options).from(element).save()
}
