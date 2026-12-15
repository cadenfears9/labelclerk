"""Static config: the 18 inventories and how each one maps into the unified view."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RAW = DATA / "raw"
DB_PATH = DATA / "fda.db"
REPORTS = ROOT / "reports"

BASE = "https://www.hfpappexternal.fda.gov/scripts/fdcc/"
LISTING_URL = BASE + "index.cfm?set={set}&showAll=true"
CSV_URL = BASE + "cfc/XMLService.cfm?method=downloadxls&set={set}"
RECORD_URL = BASE + "?set={set}&id={id}"
USER_AGENT = "fda-inventory-etl/0.1 (read-only research pipeline; one request at a time)"
REQUEST_DELAY = 0.6  # seconds between requests to hfpappexternal.fda.gov

# set name -> table name, inventory title
DATASETS = {
    "GRASNotices": ("gras_notices", "GRAS Notices"),
    "FCN": ("fcn", "Effective Food Contact Substance (FCS) Notifications"),
    "FCN-no-longer-effective": ("fcn_no_longer_effective", "FCS Notifications no longer effective"),
    "ENV-FCN": ("env_fcn", "Environmental Impact Decisions for FCS Notifications"),
    "FoodSubstances": ("food_substances", "Substances Added to Food (formerly EAFUS)"),
    "IndirectAdditives": ("indirect_additives", "Food Contact Substances Listed in 21 CFR"),
    "CEDI": ("cedi", "Cumulative Estimated Daily Intake"),
    "ColorAdditives": ("color_additives", "Regulatory Status of Color Additives"),
    "SCOGS": ("scogs", "Select Committee on GRAS Substances"),
    "TOR": ("tor", "Threshold of Regulation Exemptions"),
    "RecycledPlastics": ("recycled_plastics", "Post-Consumer Recycled Plastics Submissions"),
    "Postmarket": ("postmarket", "Post-market Determinations (not GRAS)"),
    "FinalRules": ("final_rules", "Final Rules / Orders for Food and Color Additive Petitions"),
    "FAP-CAP": ("fap_cap", "Food/Color Additive Petitions (FAP/CAP) under review"),
    "NewProteinConsultations": ("new_protein_consultations", "New Protein Consultations"),
    "NewPlantVarietyConsultations": ("new_plant_variety_consultations", "New Plant Variety Consultations"),
    "GenomeEditedPlants": ("genome_edited_plants", "Premarket Meetings on Genome Edited Plants"),
    "AnimalCellCultureFoods": ("animal_cell_culture_foods", "Animal Cell Culture Food Consultations"),
}
