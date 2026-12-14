import { setupInquiryEdits } from "./inquiry_result_edits.js?v=20261214-1";
import { setupDataGridControls } from "../components/data_grid_controls.js?v=20261122-1";
import { setupQuoteFieldComboboxes } from "../components/quote_comboboxes.js?v=20260728-1";
import { setupInquiryAdjustments } from "./inquiry_result_adjustments.js?v=20261214-1";
import { setupInquiryDownloads } from "./inquiry_result_downloads.js?v=20261212-1";
import { setupInquiryManualMapping } from "./inquiry_result_manual_mapping.js?v=20261213-1";
import { setupInquiryResultOptions } from "./inquiry_result_options.js?v=20261214-1";
import { setupInquirySourceColumns } from "./inquiry_result_source_columns.js?v=20261122-1";
import { setupInquiryProductPicker } from "./inquiry_result_product_picker.js?v=20261214-1";
import { createInquiryInitializationGate } from "./inquiry_result_rules.js?v=20261214-1";

export {
  clearQuoteCustomerValidity,
  inquiryAttachmentFilename,
} from "./inquiry_result_downloads.js?v=20261212-1";
export { inquiryImageGallery } from "./inquiry_result_images.js?v=20260808-1";
export {
  findInquiryOption,
  parseInquiryRowOptions,
} from "./inquiry_result_options.js?v=20261214-1";
export {
  createInquiryInitializationGate,
  createInquiryRequestGate,
  inquiryBldSelectionState,
  inquiryPriceAdjustment,
  inquiryProductDisplay,
  inquiryTargetAdjustment,
  rankInquiryProducts,
  validateInquiryPrice,
} from "./inquiry_result_rules.js?v=20261214-1";

const initializationGate = createInquiryInitializationGate();

export function setupInquiryResultPage(root = document) {
  if (!initializationGate.claim(root)) return false;

  setupQuoteFieldComboboxes(root);
  const table = root.querySelector(".data-grid[data-grid-key='inquiry-result'] table.data-table");
  if (!table) return false;
  const sourceFile = root.querySelector("[data-source-file]")?.dataset.sourceFile;
  setupDataGridControls(table, {
    columns: Array.from(table.querySelectorAll("thead th[data-col]"), heading => heading.dataset.col),
    storagePrefix: sourceFile ? `bld.inquiry-result.${sourceFile}` : "bld.inquiry-result",
  });
  setupInquirySourceColumns(root, table);

  const adjustments = setupInquiryAdjustments(root);
  const bindPicker = setupInquiryProductPicker(root, adjustments);
  setupInquiryEdits(root, adjustments, bindPicker);
  setupInquiryResultOptions(root, adjustments);
  setupInquiryDownloads(root, { validateAdjustments: adjustments.validateAll });
  setupInquiryManualMapping(root);
}

if (typeof document !== "undefined") setupInquiryResultPage(document);
