from __future__ import annotations

import typing as T
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pydub
import torch
from PIL import Image

from riffusion.spectrogram_params import SpectrogramParams
from riffusion.util import audio_util, image_util, torch_util


@dataclass(frozen=True)
class SpectrogramSource:
    """
    Everything besides the (possibly edited) image that is needed to rebuild the audio.

    This holds the original samples rather than the phase itself. The STFT is deterministic, so the
    phase and the unquantized magnitude can be recomputed from the samples, which are much smaller.

    The parameters live here as well as in the image, since many image editors drop EXIF tags.
    """

    params: SpectrogramParams

    # Original integer samples, (channel, samples)
    samples: np.ndarray

    # Magnitude represented by the darkest pixel value
    max_value: float

    # Pixels of the image before any edits, (frequency, time, RGB)
    pixels: np.ndarray

    @staticmethod
    def default_path(image_path: T.Union[str, Path]) -> Path:
        """
        Where the source is stored for a given image, e.g. clip.png -> clip.source.npz
        """
        return Path(image_path).with_suffix(".source.npz")

    def save(self, path: T.Union[str, Path]) -> None:
        # Write through a file handle, so that numpy doesn't change the extension
        with open(path, "wb") as f:
            np.savez_compressed(
                f,
                samples=self.samples,
                max_value=self.max_value,
                pixels=self.pixels,
                sample_rate=self.params.sample_rate,
                stereo=self.params.stereo,
                step_size_ms=self.params.step_size_ms,
                window_duration_ms=self.params.window_duration_ms,
                padded_duration_ms=self.params.padded_duration_ms,
                power_for_image=self.params.power_for_image,
            )

    @classmethod
    def load(cls, path: T.Union[str, Path]) -> SpectrogramSource:
        with np.load(path, allow_pickle=False) as data:
            return cls(
                params=SpectrogramParams.for_linear(
                    sample_rate=int(data["sample_rate"]),
                    stereo=bool(data["stereo"]),
                    step_size_ms=int(data["step_size_ms"]),
                    window_duration_ms=int(data["window_duration_ms"]),
                    padded_duration_ms=int(data["padded_duration_ms"]),
                    power_for_image=float(data["power_for_image"]),
                ),
                samples=data["samples"],
                max_value=float(data["max_value"]),
                pixels=data["pixels"],
            )


class LinearSpectrogramConverter:
    """
    Convert audio to an editable linear-frequency spectrogram image and back, keeping the phase.

    Unlike SpectrogramConverter there is no mel scaling and no Griffin-Lim, so an unedited image
    converts back to the original audio. The cost is that the image alone is not enough: the
    SpectrogramSource created along with it is required, so this can't be used for images that
    come from a model.

    The image has one row per STFT bin, from 0 Hz at the bottom to half the sample rate at the top.
    Darker is louder, as in the mel images.

    When converting back, pixels that were not edited keep their exact original magnitude. Edited
    pixels take their magnitude from the image. The phase is always the original phase at that
    time and frequency, so removing or scaling content works best. Content painted or pasted over
    something unrelated gets a phase that doesn't belong to it.
    """

    def __init__(self, params: SpectrogramParams, device: str = "cuda"):
        # With less overlap, some samples get little or no weight and can't be recovered
        if not 0 < 2 * params.hop_length <= params.win_length:
            raise ValueError("step_size_ms must be positive and at most half of window_duration_ms")
        if params.win_length > params.n_fft:
            raise ValueError("padded_duration_ms must be at least window_duration_ms")

        self.p = params

        # MPS doesn't support the double precision used here
        self.device = torch_util.check_device(device)
        if self.device.lower().startswith("mps"):
            self.device = "cpu"

        self.window = torch.hann_window(params.win_length, dtype=torch.float64, device=self.device)

    def spectrogram_from_samples(self, samples: np.ndarray) -> np.ndarray:
        """
        Compute the complex spectrogram, (channel, samples) -> (channel, frequency, time).
        """
        return (
            torch.stft(
                torch.from_numpy(samples.astype(np.float64)).to(self.device),
                n_fft=self.p.n_fft,
                hop_length=self.p.hop_length,
                win_length=self.p.win_length,
                window=self.window,
                center=True,
                # Unlike "reflect", this allows clips shorter than the window
                pad_mode="constant",
                return_complex=True,
            )
            .cpu()
            .numpy()
        )

    def samples_from_spectrogram(self, spectrogram: np.ndarray, num_samples: int) -> np.ndarray:
        """
        Inverse of spectrogram_from_samples, up to floating point error.
        """
        return (
            torch.istft(
                torch.from_numpy(spectrogram).to(self.device),
                n_fft=self.p.n_fft,
                hop_length=self.p.hop_length,
                win_length=self.p.win_length,
                window=self.window,
                center=True,
                length=num_samples,
            )
            .cpu()
            .numpy()
        )

    def spectrogram_image_from_audio(
        self,
        segment: pydub.AudioSegment,
    ) -> T.Tuple[Image.Image, SpectrogramSource]:
        """
        Compute a spectrogram image, and the source needed to convert it back to audio.
        """
        assert int(segment.frame_rate) == self.p.sample_rate, "Sample rate mismatch"
        if segment.frame_count() == 0:
            raise ValueError("Audio is empty")

        segment = audio_util.match_channels(segment, stereo=self.p.stereo)
        samples = np.array([c.get_array_of_samples() for c in segment.split_to_mono()])

        magnitude = np.abs(self.spectrogram_from_samples(samples))

        # For pure silence any scale works. Use full scale, so that painting on it is audible.
        max_value = float(np.max(magnitude)) or float(np.iinfo(samples.dtype).max)

        image = image_util.image_from_spectrogram(
            magnitude,
            power=self.p.power_for_image,
            max_value=max_value,
        )

        exif_data = self.p.to_exif()
        exif_data[SpectrogramParams.ExifTags.MAX_VALUE.value] = max_value
        exif_data[SpectrogramParams.ExifTags.LINEAR.value] = 1
        image.getexif().update(exif_data.items())

        source = SpectrogramSource(
            params=self.p,
            samples=samples,
            max_value=max_value,
            pixels=np.array(image),
        )
        return image, source

    def audio_from_spectrogram_image(
        self,
        image: Image.Image,
        source: SpectrogramSource,
    ) -> pydub.AudioSegment:
        """
        Rebuild the audio from an image that may have been edited.

        The level is not normalized, so the result can be used in place of the original.
        """
        if source.params != self.p:
            raise ValueError("The source was created with different spectrogram parameters")

        image = image_util.flatten_to_rgb(image)
        original_image = Image.fromarray(source.pixels, mode="RGB")
        if image.size != original_image.size:
            raise ValueError(
                f"Image size {image.size} does not match the original size {original_image.size}. "
                "Edits must not crop or resize the image."
            )

        def magnitude_from_image(im: Image.Image) -> np.ndarray:
            return image_util.spectrogram_from_image(
                im,
                power=self.p.power_for_image,
                stereo=self.p.stereo,
                max_value=source.max_value,
            )

        edited = magnitude_from_image(image)
        is_edited = edited != magnitude_from_image(original_image)

        spectrogram = self.spectrogram_from_samples(source.samples)
        phase = np.exp(1j * np.angle(spectrogram))
        spectrogram = np.where(is_edited, edited * phase, spectrogram)

        waveform = self.samples_from_spectrogram(spectrogram, source.samples.shape[1])

        # Convert back to the original integer type
        dtype = source.samples.dtype
        limits = np.iinfo(dtype)
        waveform = np.round(waveform)
        if np.any(waveform > limits.max) or np.any(waveform < limits.min):
            print("WARNING: Edited audio is louder than full scale, clipping")
        samples = np.clip(waveform, limits.min, limits.max).astype(dtype)

        return pydub.AudioSegment(
            data=samples.T.tobytes(),
            sample_width=dtype.itemsize,
            frame_rate=self.p.sample_rate,
            channels=samples.shape[0],
        )
