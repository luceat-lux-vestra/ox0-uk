{-# LANGUAGE OverloadedStrings #-}
-- | Pure-Haskell 4-file artifact staging and SHA-256 manifest generation.
--
-- Replaces custom C FFI @AtomicFs.hsc@: refuses pre-existing staging directories,
-- writes strictly the 4 allowlisted public files via temporary sibling files +
-- @renameFile@, enforces strict 4-file non-symlink regular-file validation on
-- directory load, and emits a verifiable pure-Haskell SHA-256 manifest.
module Ox0.Site.Staging
  ( publicFileNames
  , stagePublicArtifacts
  , loadPublicArtifacts
  , computeManifest
  , writeAtomic
  ) where

import Control.Exception (IOException, bracketOnError, onException, try)
import Control.Monad (unless)
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import Data.List (sort)
import qualified Data.Map.Strict as Map
import Data.Text (Text)
import Ox0.Crypto.Sha256 (sha256Hex)
import Ox0.Site.Contract (PublicArtifactSet (..))
import System.Directory
  ( createDirectory
  , doesDirectoryExist
  , doesPathExist
  , listDirectory
  , pathIsSymbolicLink
  , removeFile
  , removePathForcibly
  , renameFile
  )
import System.FilePath ((</>), dropTrailingPathSeparator, takeDirectory, takeFileName)
import System.IO (hClose, openBinaryTempFileWithDefaultPermissions)
import System.Posix.Files (FileStatus, getSymbolicLinkStatus, isRegularFile, isSymbolicLink)

publicFileNames :: [FilePath]
publicFileNames = ["index.html", "styles.css", "robots.txt", "sitemap.xml"]

computeManifest :: PublicArtifactSet -> Map.Map FilePath Text
computeManifest art =
  Map.fromList
    [ ("index.html",  sha256Hex (pasIndexHtml art))
    , ("styles.css",  sha256Hex (pasStylesCss art))
    , ("robots.txt",  sha256Hex (pasRobotsTxt art))
    , ("sitemap.xml", sha256Hex (pasSitemapXml art))
    ]

-- | Stage the 4 verified public files into a fresh, non-existent directory.
stagePublicArtifacts :: FilePath -> PublicArtifactSet -> IO (Either String (Map.Map FilePath Text))
stagePublicArtifacts stageDir art = do
  exists <- doesPathExist stageDir
  if exists
    then pure (Left ("refusing to stage into pre-existing path: " <> stageDir))
    else do
      eMkdir <- try (createDirectory stageDir) :: IO (Either IOException ())
      case eMkdir of
        Left ex ->
          pure (Left ("failed to create staging directory " <> stageDir <> ": " <> show ex))
        Right () -> do
          let cleanup = do
                _ <- try (removePathForcibly stageDir) :: IO (Either IOException ())
                pure ()
          eStage <- try (stageWork `onException` cleanup) :: IO (Either IOException (Map.Map FilePath Text))
          case eStage of
            Right manifest -> pure (Right manifest)
            Left ex ->
              pure (Left ("staging failed in " <> stageDir <> ": " <> show ex))
  where
    stageWork = do
      writeAtomic (stageDir </> "index.html")  (pasIndexHtml art)
      writeAtomic (stageDir </> "styles.css")  (pasStylesCss art)
      writeAtomic (stageDir </> "robots.txt")  (pasRobotsTxt art)
      writeAtomic (stageDir </> "sitemap.xml") (pasSitemapXml art)
      entries <- listDirectory stageDir
      unless (sort entries == sort publicFileNames) $
        ioError (userError "staged directory contents violated 4-file contract")
      pure (computeManifest art)

writeAtomic :: FilePath -> ByteString -> IO ()
writeAtomic target bytes =
  bracketOnError
    (openBinaryTempFileWithDefaultPermissions (takeDirectory target) (takeFileName target <> ".tmp"))
    (\(tmp, handle) -> do
      _ <- try (hClose handle) :: IO (Either IOException ())
      _ <- try (removeFile tmp) :: IO (Either IOException ())
      pure ())
    (\(tmp, handle) -> do
      BS.hPut handle bytes
      hClose handle
      renameFile tmp target)

-- | Load strictly the 4 canonical regular (non-symlink) public files from a directory.
-- Rejects missing files, unexpected extra files/subdirectories, and symbolic links.
loadPublicArtifacts :: FilePath -> IO (Either String PublicArtifactSet)
loadPublicArtifacts rawDir = do
  let dir = dropTrailingPathSeparator rawDir
  isDir <- doesDirectoryExist dir
  if not isDir
    then pure (Left ("site directory does not exist: " <> dir))
    else do
      dirSymlink <- pathIsSymbolicLink dir
      if dirSymlink
        then pure (Left ("site directory must not be a symbolic link: " <> dir))
        else do
          eEntries <- try (listDirectory dir) :: IO (Either IOException [FilePath])
          case eEntries of
            Left ex ->
              pure (Left ("cannot list site directory " <> dir <> ": " <> show ex))
            Right entries -> do
              let missing = filter (`notElem` entries) publicFileNames
                  allowed = "assets" : publicFileNames
                  extras  = filter (`notElem` allowed) entries
              if not (null missing)
                then pure (Left ("missing public files: " <> unwords missing))
                else if not (null extras)
                  then pure (Left ("unexpected extra entries in public site directory: " <> unwords extras))
                  else do
                    eCheck <- checkRegularNonSymlink dir publicFileNames
                    eAssets <- if "assets" `elem` entries
                      then checkAssetsDir (dir </> "assets")
                      else pure (Right ())
                    case (eCheck, eAssets) of
                      (Left err, _) -> pure (Left err)
                      (_, Left err) -> pure (Left err)
                      (Right (), Right ()) -> do
                        eFiles <- try (readFourFiles dir) :: IO (Either IOException PublicArtifactSet)
                        case eFiles of
                          Left ex   -> pure (Left ("cannot read public files: " <> show ex))
                          Right art -> pure (Right art)

checkAssetsDir :: FilePath -> IO (Either String ())
checkAssetsDir assetsDir = do
  sym <- pathIsSymbolicLink assetsDir
  if sym
    then pure (Left ("assets directory must not be a symbolic link: " <> assetsDir))
    else do
      isDir <- doesDirectoryExist assetsDir
      if not isDir
        then pure (Left ("assets entry is not a directory: " <> assetsDir))
        else do
          eEntries <- try (listDirectory assetsDir) :: IO (Either IOException [FilePath])
          case eEntries of
            Left ex -> pure (Left ("cannot list assets directory: " <> show ex))
            Right files -> checkRegularNonSymlink assetsDir files

checkRegularNonSymlink :: FilePath -> [FilePath] -> IO (Either String ())
checkRegularNonSymlink _ [] = pure (Right ())
checkRegularNonSymlink dir (f:fs) = do
  let full = dir </> f
  eStat <- try (getSymbolicLinkStatus full) :: IO (Either IOException FileStatus)
  case eStat of
    Left ex -> pure (Left ("cannot stat public entry " <> f <> ": " <> show ex))
    Right st
      | isSymbolicLink st ->
          pure (Left ("public file must not be a symbolic link: " <> f))
      | not (isRegularFile st) ->
          pure (Left ("public entry is not a regular file: " <> f))
      | otherwise -> checkRegularNonSymlink dir fs

readFourFiles :: FilePath -> IO PublicArtifactSet
readFourFiles dir =
  PublicArtifactSet
    <$> BS.readFile (dir </> "index.html")
    <*> BS.readFile (dir </> "styles.css")
    <*> BS.readFile (dir </> "robots.txt")
    <*> BS.readFile (dir </> "sitemap.xml")
