from aicsimageio import AICSImage
from aicsimageio.readers.bioformats_reader import BioformatsReader


FILE_PATH = "/Volumes/Untitled/Amit/11.6/exp002_small activation13% on the right cell_0001_LSM.oir"

image = AICSImage(FILE_PATH, reader=BioformatsReader)
matrices = image.data
