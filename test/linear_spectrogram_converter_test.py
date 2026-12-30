import typing as T

import numpy as np
import pydub
import torch
from PIL import Image, ImageDraw

from riffusion.cli import audio_to_linear_image, image_to_audio, linear_image_to_audio
from riffusion.linear_spectrogram_converter import LinearSpectrogramConverter, SpectrogramSource
from riffusion.spectrogram_image_converter import SpectrogramImageConverter
from riffusion.spectrogram_params import SpectrogramParams
from riffusion.util import image_util

from .test_case import TestCase


def to_array(segment: pydub.AudioSegment) -> np.ndarray:
    """
    Get samples as (channel, samples) floats.
    """
    return np.array([c.get_array_of_samples() for c in segment.split_to_mono()], dtype=np.float64)


def magnitudes(waveform: np.ndarray) -> np.ndarray:
    """
    STFT magnitudes to measure errors with. Deliberately not the settings of either converter.
    """
    window = torch.hann_window(2048, dtype=torch.float64)
    spectrogram = torch.stft(
        torch.from_numpy(waveform), n_fft=2048, hop_length=512, window=window, return_complex=True
    )
    return spectrogram.abs().numpy()


def waveform_snr_db(expected: np.ndarray, actual: np.ndarray) -> float:
    """
    Signal to error ratio of the waveform, after matching the volume. Higher is better.
    """
    num = min(expected.shape[1], actual.shape[1])
    expected, actual = expected[:, :num], actual[:, :num]
    if np.array_equal(expected, actual):
        return float("inf")
    error = expected - actual * np.sum(expected * actual) / np.sum(actual**2)
    return float(10 * np.log10(np.sum(expected**2) / np.sum(error**2)))


def magnitude_error(expected: np.ndarray, actual: np.ndarray) -> float:
    """
    Relative error of the STFT magnitudes, after matching the volume. Lower is better.

    This ignores phase, so it doesn't penalize the mel path for a phase it never had.
    """
    num = min(expected.shape[1], actual.shape[1])
    a, b = magnitudes(expected[:, :num]), magnitudes(actual[:, :num])
    error = a - b * np.sum(a * b) / np.sum(b**2)
    return float(np.linalg.norm(error) / np.linalg.norm(a))


class LinearSpectrogramConverterTest(TestCase):
    """
    Test going from audio to a linear spectrogram image to audio, with and without edits.
    """

    AUDIO_PATH = (
        TestCase.TEST_DATA_PATH
        / "tired_traveler"
        / "clips"
        / "clip_2_start_103694_ms_duration_5678_ms.wav"
    )

    def round_trip(
        self,
        segment: pydub.AudioSegment,
        edit: T.Callable[[Image.Image], Image.Image] = lambda image: image,
        **kwargs: T.Any,
    ) -> pydub.AudioSegment:
        params = SpectrogramParams.for_linear(
            sample_rate=segment.frame_rate, stereo=segment.channels == 2, **kwargs
        )
        converter = LinearSpectrogramConverter(params=params, device=self.DEVICE)
        image, source = converter.spectrogram_image_from_audio(segment)
        self.assertEqual(image.height, params.num_frequencies)
        return converter.audio_from_spectrogram_image(edit(image), source)

    def test_error_compared_to_mel(self) -> None:
        """
        Compare the errors of both paths. Two seconds are enough, since the mel path is slow.
        """
        segment = pydub.AudioSegment.from_file(self.AUDIO_PATH)[:2000].set_channels(1)
        expected = to_array(segment)

        torch.manual_seed(0)
        mel_converter = SpectrogramImageConverter(
            params=SpectrogramParams(
                sample_rate=segment.frame_rate, min_frequency=20, max_frequency=20000
            ),
            device=self.DEVICE,
        )
        mel_image = mel_converter.spectrogram_image_from_audio(segment)

        # A change of one level in every pixel means that all magnitudes come from the 8-bit image
        def change_all_pixels(image: Image.Image) -> Image.Image:
            return image.point(lambda x: x - 1 if x > 0 else x + 1)

        results = {
            "mel": mel_converter.audio_from_spectrogram_image(mel_image),
            "linear": self.round_trip(segment),
            "linear, all pixels edited": self.round_trip(segment, edit=change_all_pixels),
        }
        snr = {k: waveform_snr_db(expected, to_array(v)) for k, v in results.items()}
        error = {k: magnitude_error(expected, to_array(v)) for k, v in results.items()}

        print(f"\n{'Round trip':<28}{'Waveform SNR':>14}{'Magnitude error':>18}")
        for name in results:
            print(f"{name:<28}{snr[name]:>11.1f} dB{100 * error[name]:>17.3f}%")

        np.testing.assert_array_equal(to_array(results["linear"]), expected)

        # The finding which motivates the linear path: no usable phase, and audible spectral error
        self.assertLess(snr["mel"], 3)
        self.assertGreater(error["mel"], 0.05)

        self.assertGreater(snr["linear, all pixels edited"], 25)
        self.assertLess(error["linear, all pixels edited"], error["mel"] / 3)

    def test_unedited_is_exact(self) -> None:
        """
        An unedited round trip returns the same samples for all kinds of audio.
        """
        stereo = pydub.AudioSegment.from_file(self.AUDIO_PATH)[:500]
        mono = stereo.set_channels(1)
        cases = {
            "stereo": stereo,
            "8 bit": mono.set_sample_width(1),
            "32 bit": mono.set_sample_width(4),
            # The FFT size is odd for this one
            "11025 Hz": mono.set_frame_rate(11025),
            "shorter than the window": mono[:7],
            "silence": pydub.AudioSegment.silent(200, frame_rate=44100),
        }
        for name, segment in cases.items():
            with self.subTest(name):
                actual = self.round_trip(segment)
                self.assertEqual(actual.frame_rate, segment.frame_rate)
                self.assertEqual(actual.sample_width, segment.sample_width)
                self.assertEqual(actual.channels, segment.channels)
                np.testing.assert_array_equal(to_array(actual), to_array(segment))

        with self.subTest("window and step"):
            actual = self.round_trip(mono, step_size_ms=4, window_duration_ms=23)
            np.testing.assert_array_equal(to_array(actual), to_array(mono))

    def test_edit_region(self) -> None:
        """
        Erasing or painting a rectangle changes that time and frequency range and nothing else.
        """
        sample_rate = 44100
        rng = np.random.default_rng(0)
        noise = (3000 * rng.standard_normal(2 * sample_rate)).clip(-32768, 32767).astype(np.int16)
        segment = pydub.AudioSegment(
            data=noise.tobytes(), sample_width=2, frame_rate=sample_rate, channels=1
        )

        # Edit 0.8 to 1.2 seconds, 3 to 5 kHz. There are 10 ms per column and 20 Hz per row.
        def draw(level: int) -> T.Callable[[Image.Image], Image.Image]:
            def edit(image: Image.Image) -> Image.Image:
                top, bottom = (image.height - 1 - hz // 20 for hz in (5000, 3000))
                image = image.copy()
                ImageDraw.Draw(image).rectangle((80, top, 120, bottom), fill=(level,) * 3)
                return image

            return edit

        before = to_array(segment)

        def band_power(waveform: np.ndarray, seconds: T.Tuple, hz: T.Tuple) -> float:
            start, end = (int(s * sample_rate) for s in seconds)
            clip = waveform[0, start:end] * np.hanning(end - start)
            spectrum = np.abs(np.fft.rfft(clip)) ** 2
            frequencies = np.fft.rfftfreq(end - start, 1 / sample_rate)
            return float(np.sum(spectrum[(frequencies >= hz[0]) & (frequencies <= hz[1])]))

        # Change in dB of the region for each edit
        for level, check in ((255, lambda db: db < -40), (0, lambda db: db > 6)):
            with self.subTest(level=level):
                after = to_array(self.round_trip(segment, edit=draw(level)))

                def change_db(seconds: T.Tuple, hz: T.Tuple) -> float:
                    return 10 * np.log10(
                        band_power(after, seconds, hz) / band_power(before, seconds, hz)
                    )

                region = (0.9, 1.1)
                self.assertTrue(check(change_db(region, (3200, 4800))))

                # The same time, at other frequencies
                self.assertLess(abs(change_db(region, (0, 2800))), 0.1)
                self.assertLess(abs(change_db(region, (5200, 22050))), 0.1)

                # Other times are exactly the same, starting one window away from the edit
                margin = 0.05
                first, last = (int(t * sample_rate) for t in (0.8 - margin, 1.2 + margin))
                np.testing.assert_array_equal(after[:, :first], before[:, :first])
                np.testing.assert_array_equal(after[:, last:], before[:, last:])

    def test_edit_one_stereo_channel(self) -> None:
        segment = pydub.AudioSegment.from_file(self.AUDIO_PATH)[:500]

        def erase_left(image: Image.Image) -> Image.Image:
            red, green, blue = image.split()
            return Image.merge("RGB", (red, green.point(lambda _: 255), blue))

        left, right = to_array(self.round_trip(segment, edit=erase_left))
        self.assertTrue(np.all(left == 0))
        np.testing.assert_array_equal(right, to_array(segment)[1])

    def test_image_formats(self) -> None:
        """
        Image editors may change the mode, and erase to transparent.
        """
        segment = pydub.AudioSegment.from_file(self.AUDIO_PATH)[:500].set_channels(1)
        for mode in ("L", "LA", "RGBA"):
            with self.subTest(mode):
                actual = self.round_trip(segment, edit=lambda image: image.convert(mode))
                np.testing.assert_array_equal(to_array(actual), to_array(segment))

        erased = self.round_trip(segment, edit=lambda image: Image.new("RGBA", image.size))
        self.assertTrue(np.all(to_array(erased) == 0))

        with self.assertRaisesRegex(ValueError, "Unsupported image mode"):
            self.round_trip(segment, edit=lambda image: image.convert("F"))
        with self.assertRaisesRegex(ValueError, "crop or resize"):
            self.round_trip(segment, edit=lambda image: image.resize((100, 100)))

    def test_step_size_too_long(self) -> None:
        with self.assertRaisesRegex(ValueError, "at most half"):
            LinearSpectrogramConverter(
                SpectrogramParams.for_linear(step_size_ms=30, window_duration_ms=50),
                device=self.DEVICE,
            )

    def test_cli(self) -> None:
        """
        Test audio-to-linear-image and linear-image-to-audio.
        """
        output_dir = self.get_tmp_dir("linear_image_")
        image_path = output_dir / "clip.png"
        audio_path = output_dir / "clip.wav"

        audio_to_linear_image(
            audio=str(self.AUDIO_PATH), image=str(image_path), stereo=True, device=self.DEVICE
        )
        source_path = output_dir / "clip.source.npz"
        self.assertEqual(SpectrogramSource.default_path(image_path), source_path)
        self.assertTrue(source_path.exists())

        exif = image_util.exif_from_image(Image.open(image_path))
        self.assertEqual(exif["LINEAR"], 1)
        self.assertEqual(exif["NUM_FREQUENCIES"], Image.open(image_path).height)

        # Drop the exif data and rename, as when exporting from an image editor
        edited_path = output_dir / "edited.png"
        Image.fromarray(np.array(Image.open(image_path))).save(edited_path)

        expected = to_array(pydub.AudioSegment.from_file(self.AUDIO_PATH))
        for path, source in ((image_path, ""), (edited_path, str(source_path))):
            linear_image_to_audio(
                image=str(path), audio=str(audio_path), source=source, device=self.DEVICE
            )
            np.testing.assert_array_equal(
                to_array(pydub.AudioSegment.from_file(audio_path)), expected
            )

        with self.assertRaisesRegex(FileNotFoundError, "--source"):
            linear_image_to_audio(image=str(edited_path), audio=str(audio_path), device=self.DEVICE)

        # The mel command should not misread the image
        with self.assertRaisesRegex(ValueError, "linear-image-to-audio"):
            image_to_audio(image=str(image_path), audio=str(audio_path), device=self.DEVICE)


if __name__ == "__main__":
    TestCase.main()
